import asyncio
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.clients.toss_client import PaymentApprover
from app.core.auth import AuthUser, require_user
from app.core.config import Settings, get_settings
from app.core.errors import ApiError
from app.main import create_app
from app.models.member import MemberRow, SkinSubscriptionCheckoutRow
from app.repositories.member_repository import MemberRepository
from app.repositories.skin_subscription_checkout_repository import (
    SkinSubscriptionCheckoutRepository,
)
from app.schemas.payment import ConfirmPaymentRequest
from app.services.member_service import TERMS_VERSION
from app.services.skin_subscription_checkout_service import (
    SkinSubscriptionCheckoutService,
    get_skin_subscription_checkout_service,
)

START = "/api/payments/skin-subscription"
CONFIRM = f"{START}/confirm"
DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def sandbox_settings():
    return Settings(
        _env_file=None,
        env="production",
        toss_client_key="test_gck_cart",
        toss_secret_key="test_gsk_cart",
        payment_web_base_url="https://checkout.example",
    )


@pytest.fixture
def checkout(monkeypatch, sandbox_settings):
    settings = sandbox_settings
    member = MemberRow(
        id="member-1", terms_version=TERMS_VERSION, terms_agreed_at=datetime.now(UTC)
    )
    rows = {}
    store = AsyncMock(spec=SkinSubscriptionCheckoutRepository)
    store.lock_member.return_value = member
    store.get.side_effect = lambda order_id, **kwargs: rows.get(order_id)

    def create(order_id, member_id, amount, token_hash, expires_at):
        rows[order_id] = SkinSubscriptionCheckoutRow(
            id=order_id,
            member_id=member_id,
            amount_krw=amount,
            token_hash=token_hash,
            expires_at=expires_at,
        )

    def activate(row, member, payment_key, until):
        row.activated_until = member.skin_subscription_until = until
        row.payment_key = payment_key

    store.create.side_effect = create
    store.activate.side_effect = activate
    toss = AsyncMock(spec=PaymentApprover)
    toss.approve.return_value = "DONE"
    service = SkinSubscriptionCheckoutService(store, toss, settings)
    monkeypatch.setattr(get_settings(), "env", "production")
    app = create_app()
    app.dependency_overrides[require_user] = lambda: AuthUser(id=member.id, email=None)
    app.dependency_overrides[get_skin_subscription_checkout_service] = lambda: service
    return TestClient(app), member, toss, settings


def checkout_details(client):
    response = client.post(START)
    assert response.status_code == 200, response.text
    url = urlsplit(response.json()["checkoutUrl"])
    assert url.netloc == "checkout.example"
    body = {
        "orderId": url.path.rsplit("/", 1)[1],
        "checkoutToken": parse_qs(url.query)["token"][0],
        "amount": 9900,
        "paymentKey": "test-payment",
    }
    return f"{url.path}?{url.query}", body


def test_test_widget_payment_activates_only_once(checkout):
    client, member, toss, settings = checkout
    assert settings.skin_subscription_mode == "test_checkout"
    path, body = checkout_details(client)
    page = client.get(path)
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "test_gck_cart" in page.text
    assert "test_gsk_cart" not in page.text
    assert "https://js.tosspayments.com/v2/standard" in page.text
    assert "/pay/membership/success" in page.text
    assert CONFIRM in client.get("/pay/membership/success").text

    assert client.post(CONFIRM, json={**body, "checkoutToken": "x" * 32}).status_code == 404
    assert client.post(CONFIRM, json={**body, "amount": 1}).status_code == 400
    toss.approve.assert_not_awaited()
    assert member.skin_subscription_until is None

    assert client.post(CONFIRM, json=body).status_code == 204
    until = member.skin_subscription_until
    assert 29 < (until - datetime.now(UTC)).total_seconds() / 86400 <= 30
    assert client.post(CONFIRM, json=body).status_code == 204
    assert member.skin_subscription_until == until
    assert client.post(CONFIRM, json={**body, "paymentKey": "other"}).status_code == 400
    toss.approve.assert_awaited_once_with("test-payment", body["orderId"], 9900)


@pytest.mark.parametrize(
    ("client_key", "secret_key"),
    [
        ("live_gck_cart", "live_gsk_cart"),
        ("live_gck_cart", "test_gsk_cart"),
        ("test_gck_cart", "live_gsk_cart"),
    ],
)
def test_live_keys_cannot_use_membership_checkout(checkout, client_key, secret_key):
    client, member, toss, settings = checkout
    path, body = checkout_details(client)
    settings.toss_client_key = client_key
    settings.toss_secret_key = secret_key
    assert settings.skin_subscription_mode == "unavailable"
    assert client.post(START).status_code == 503
    assert client.get(path).status_code == 503
    assert client.post(CONFIRM, json=body).status_code == 503
    assert member.skin_subscription_until is None
    toss.approve.assert_not_awaited()


def test_checkout_approver_uses_shared_test_secret(monkeypatch, sandbox_settings):
    service_module = "app.services.skin_subscription_checkout_service"
    build_approver = Mock()
    monkeypatch.setattr(f"{service_module}.get_settings", lambda: sandbox_settings)
    monkeypatch.setattr(f"{service_module}.TossPaymentsClient", build_approver)

    get_skin_subscription_checkout_service(AsyncMock(spec=AsyncSession))

    build_approver.assert_called_once_with("test_gsk_cart")


def test_waits_for_confirmed_payment_and_recovers_retry(checkout):
    client, member, toss, _ = checkout
    _, body = checkout_details(client)
    toss.approve.return_value = "WAITING_FOR_DEPOSIT"
    toss.lookup.return_value = "WAITING_FOR_DEPOSIT"
    pending = client.post(CONFIRM, json=body)
    assert pending.status_code == 409
    assert pending.json()["code"] == "payment_pending"
    assert member.skin_subscription_until is None

    toss.approve.side_effect = ApiError(502, "Connection lost", "payment_upstream")
    toss.lookup.return_value = "DONE"
    assert client.post(CONFIRM, json=body).status_code == 204
    assert member.skin_subscription_until is not None


@pytest.mark.integration
@pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL not set")
def test_concurrent_confirmations_commit_a_single_grant(sandbox_settings):
    async def run():
        engine = create_async_engine(DATABASE_URL)
        member_id = f"checkout-test-{uuid4().hex}"
        toss = AsyncMock(spec=PaymentApprover)
        toss.approve.return_value = "DONE"
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await MemberRepository(session).save_terms(
                    member_id, TERMS_VERSION, datetime.now(UTC)
                )
                service = SkinSubscriptionCheckoutService(
                    SkinSubscriptionCheckoutRepository(session, guard_deletion=False),
                    toss,
                    sandbox_settings,
                )
                checkout_url = urlsplit((await service.start(member_id)).checkout_url)
            order_id = checkout_url.path.rsplit("/", 1)[1]
            body = ConfirmPaymentRequest(
                orderId=order_id,
                paymentKey="test-" + uuid4().hex,
                checkoutToken=parse_qs(checkout_url.query)["token"][0],
                amount=9900,
            )

            async def confirm():
                async with AsyncSession(engine, expire_on_commit=False) as session:
                    service = SkinSubscriptionCheckoutService(
                        SkinSubscriptionCheckoutRepository(session, guard_deletion=False),
                        toss,
                        sandbox_settings,
                    )
                    await service.confirm(body)

            await asyncio.gather(confirm(), confirm())
            toss.approve.assert_awaited_once()
            async with AsyncSession(engine) as session:
                members = MemberRepository(session)
                checkouts = SkinSubscriptionCheckoutRepository(session, guard_deletion=False)
                saved = await checkouts.get(order_id)
                member = await members.get(member_id)
                assert saved.activated_until > datetime.now(UTC)
                assert member.skin_subscription_until == saved.activated_until
                await members.delete(member_id)
                assert await checkouts.get(order_id) is None
        finally:
            await engine.dispose()

    asyncio.run(run())
