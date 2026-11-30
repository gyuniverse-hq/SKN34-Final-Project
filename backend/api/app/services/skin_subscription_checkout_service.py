import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.toss_client import PaymentApprover, TossPaymentsClient
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.core.errors import ApiError
from app.models.member import MemberRow, SkinSubscriptionCheckoutRow
from app.repositories.skin_subscription_checkout_repository import (
    SkinSubscriptionCheckoutRepository,
)
from app.schemas.member import SkinSubscriptionCheckout
from app.schemas.payment import ConfirmPaymentRequest
from app.services.member_service import TERMS_VERSION
from app.services.payment_pages import checkout_page

SUBSCRIPTION_AMOUNT_KRW = 9_900
SUBSCRIPTION_DURATION = timedelta(days=30)
CHECKOUT_DURATION = timedelta(minutes=30)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _require_inactive_member(member: MemberRow | None) -> MemberRow:
    if member is None or member.terms_version != TERMS_VERSION:
        raise ApiError(409, "Agree to the current terms first", "terms_required")
    if member.skin_subscription_until and member.skin_subscription_until > datetime.now(UTC):
        raise ApiError(409, "Subscription is already active", "subscription_active")
    return member


class SkinSubscriptionCheckoutService:
    def __init__(
        self,
        checkouts: SkinSubscriptionCheckoutRepository,
        approver: PaymentApprover,
        settings: Settings,
    ) -> None:
        self._checkouts = checkouts
        self._approver = approver
        self._settings = settings

    def _require_checkout_enabled(self) -> None:
        if self._settings.skin_subscription_mode != "test_checkout":
            raise ApiError(503, "Membership test checkout is unavailable", "payment_unavailable")

    async def start(self, member_id: str) -> SkinSubscriptionCheckout:
        self._require_checkout_enabled()
        _require_inactive_member(await self._checkouts.lock_member(member_id))
        order_id = f"skin-{uuid4().hex}"
        token = secrets.token_urlsafe(32)
        await self._checkouts.create(
            order_id,
            member_id,
            SUBSCRIPTION_AMOUNT_KRW,
            _token_hash(token),
            datetime.now(UTC) + CHECKOUT_DURATION,
        )
        base = (self._settings.payment_web_base_url or "").rstrip("/")
        return SkinSubscriptionCheckout(
            checkout_url=f"{base}/pay/membership/{order_id}?token={token}"
        )

    async def page(self, order_id: str, token: str) -> str:
        self._require_checkout_enabled()
        checkout = await self._get(order_id, token)
        if checkout.activated_until is not None or checkout.expires_at <= datetime.now(UTC):
            raise ApiError(404, "Checkout has closed", "not_found")
        return checkout_page(
            client_key=self._settings.skin_subscription_test_client_key or "",
            order_id=checkout.id,
            order_name="VISHUE 멤버십 30일",
            amount=checkout.amount_krw,
            checkout_token=token,
            membership_test=True,
        )

    async def confirm(self, body: ConfirmPaymentRequest) -> None:
        self._require_checkout_enabled()
        checkout = await self._get(body.order_id, body.checkout_token)
        # Lock the member first, including when deletion cascades to its checkouts.
        member = await self._checkouts.lock_member(checkout.member_id)
        checkout = await self._get(body.order_id, body.checkout_token, lock=True)
        if checkout.amount_krw != body.amount or (
            checkout.payment_key is not None and checkout.payment_key != body.payment_key
        ):
            raise ApiError(400, "Payment does not match this checkout", "invalid_payment")
        if checkout.activated_until is not None:
            return
        if checkout.expires_at <= datetime.now(UTC):
            raise ApiError(409, "Checkout has expired", "checkout_expired")
        member = _require_inactive_member(member)
        await self._approve(body.payment_key, checkout.id, checkout.amount_krw)
        await self._checkouts.activate(
            checkout, member, body.payment_key, datetime.now(UTC) + SUBSCRIPTION_DURATION
        )

    async def _get(
        self, order_id: str, token: str, *, lock: bool = False
    ) -> SkinSubscriptionCheckoutRow:
        checkout = await self._checkouts.get(order_id, lock=lock)
        if checkout is None or not secrets.compare_digest(checkout.token_hash, _token_hash(token)):
            raise ApiError(404, "Checkout was not found", "not_found")
        return checkout

    async def _approve(self, payment_key: str, order_id: str, amount: int) -> None:
        try:
            status = await self._approver.approve(payment_key, order_id, amount)
        except ApiError as error:
            # Recover when Toss approved the payment but we did not commit the membership.
            if error.code not in {"payment_failed", "payment_upstream"}:
                raise
            if await self._approver.lookup(payment_key, order_id, amount) != "DONE":
                raise
            return
        if (
            status != "DONE"
            and await self._approver.lookup(payment_key, order_id, amount) != "DONE"
        ):
            raise ApiError(409, "Payment confirmation is pending", "payment_pending")


def get_skin_subscription_checkout_service(
    session: AsyncSession = Depends(get_session),
) -> SkinSubscriptionCheckoutService:
    settings = get_settings()
    secret = settings.skin_subscription_test_secret_key
    return SkinSubscriptionCheckoutService(
        SkinSubscriptionCheckoutRepository(
            session,
            guard_deletion=settings.env in {"local", "test"}
            or settings.g7_account_deletion_enabled,
        ),
        TossPaymentsClient(
            secret.get_secret_value()
            if settings.skin_subscription_mode == "test_checkout" and secret
            else None
        ),
        settings,
    )
