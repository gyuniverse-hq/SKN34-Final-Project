from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import HTMLResponse

from app.core.auth import AuthUser, require_user
from app.schemas.member import SkinSubscriptionCheckout
from app.schemas.payment import (
    ConfirmPaymentRequest,
    CreateOrderRequest,
    CreateOrderResponse,
    OrderHistoryDetail,
    OrderHistoryPage,
    OrderStatus,
    PaymentResult,
)
from app.services.payment_pages import (
    checkout_page,
    fail_page,
    membership_result_page,
    success_page,
)
from app.services.payment_service import PaymentService, get_payment_service
from app.services.skin_subscription_checkout_service import (
    SkinSubscriptionCheckoutService,
    get_skin_subscription_checkout_service,
)

router = APIRouter(tags=["payments"])
api = APIRouter(prefix="/api/payments", tags=["payments"])
_CHECKOUT_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


@api.post("/orders", response_model=CreateOrderResponse)
async def create_order(
    body: CreateOrderRequest,
    user: AuthUser = Depends(require_user),
    service: PaymentService = Depends(get_payment_service),
) -> CreateOrderResponse:
    return await service.create_order(user.id, body)


@api.get("/orders", response_model=OrderHistoryPage)
async def order_history(
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
    user: AuthUser = Depends(require_user),
    service: PaymentService = Depends(get_payment_service),
) -> OrderHistoryPage:
    return await service.history(user.id, limit, offset)


@api.get("/orders/{order_id}/detail", response_model=OrderHistoryDetail)
async def order_history_detail(
    order_id: str,
    user: AuthUser = Depends(require_user),
    service: PaymentService = Depends(get_payment_service),
) -> OrderHistoryDetail:
    return await service.history_detail(user.id, order_id)


@api.get("/orders/{order_id}", response_model=OrderStatus)
async def order_status(
    order_id: str,
    user: AuthUser = Depends(require_user),
    service: PaymentService = Depends(get_payment_service),
) -> OrderStatus:
    return await service.order_status(user.id, order_id)


@api.post("/orders/{order_id}/close", response_model=OrderStatus)
async def close_checkout(
    order_id: str,
    user: AuthUser = Depends(require_user),
    service: PaymentService = Depends(get_payment_service),
) -> OrderStatus:
    return await service.close_checkout(user.id, order_id)


@api.post("/confirm", response_model=PaymentResult)
async def confirm(
    body: ConfirmPaymentRequest, service: PaymentService = Depends(get_payment_service)
) -> PaymentResult:
    return await service.confirm(body)


@api.post("/skin-subscription", response_model=SkinSubscriptionCheckout)
async def start_skin_subscription_checkout(
    user: AuthUser = Depends(require_user),
    service: SkinSubscriptionCheckoutService = Depends(get_skin_subscription_checkout_service),
) -> SkinSubscriptionCheckout:
    return await service.start(user.id)


@api.post("/skin-subscription/confirm", status_code=204)
async def confirm_skin_subscription_checkout(
    body: ConfirmPaymentRequest,
    service: SkinSubscriptionCheckoutService = Depends(get_skin_subscription_checkout_service),
) -> Response:
    await service.confirm(body)
    return Response(status_code=204)


@router.get("/pay/membership/success", response_class=HTMLResponse)
async def skin_subscription_success() -> HTMLResponse:
    return HTMLResponse(membership_result_page(confirm=True), headers=_CHECKOUT_HEADERS)


@router.get("/pay/membership/fail", response_class=HTMLResponse)
async def skin_subscription_fail() -> HTMLResponse:
    return HTMLResponse(membership_result_page(confirm=False), headers=_CHECKOUT_HEADERS)


@router.get("/pay/membership/{order_id}", response_class=HTMLResponse)
async def skin_subscription_checkout(
    order_id: str,
    token: str = Query(min_length=32, max_length=128),
    service: SkinSubscriptionCheckoutService = Depends(get_skin_subscription_checkout_service),
) -> HTMLResponse:
    return HTMLResponse(await service.page(order_id, token), headers=_CHECKOUT_HEADERS)


@router.get("/pay/success", response_class=HTMLResponse)
async def success() -> HTMLResponse:
    return HTMLResponse(success_page())


@router.get("/pay/fail", response_class=HTMLResponse)
async def fail() -> HTMLResponse:
    return HTMLResponse(fail_page())


# Declared after /pay/success and /pay/fail so those fixed paths are not captured as an order id.
@router.get("/pay/{order_id}", response_class=HTMLResponse)
async def checkout(
    order_id: str,
    token: str = Query(min_length=32, max_length=128),
    service: PaymentService = Depends(get_payment_service),
) -> HTMLResponse:
    order = await service.checkout(order_id, token)
    settings = service._settings
    return HTMLResponse(
        checkout_page(
            client_key=settings.toss_client_key or "",
            order_id=order.order_id,
            order_name=order.order_name,
            amount=order.amount,
            checkout_token=order.checkout_token,
        )
    )
