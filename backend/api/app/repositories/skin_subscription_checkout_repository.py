from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.member import MemberRow, SkinSubscriptionCheckoutRow
from app.repositories.member_repository import MemberRepository


class SkinSubscriptionCheckoutRepository:
    def __init__(self, session: AsyncSession, *, guard_deletion: bool) -> None:
        self._session = session
        self._members = MemberRepository(session, guard_deletion=guard_deletion)

    async def lock_member(self, member_id: str) -> MemberRow | None:
        await self._members.require_available(member_id, write=True)
        return await self._session.scalar(
            select(MemberRow).where(MemberRow.id == member_id).with_for_update()
        )

    async def create(
        self, order_id: str, member_id: str, amount: int, token_hash: str, expires_at: datetime
    ) -> None:
        self._session.add(
            SkinSubscriptionCheckoutRow(
                id=order_id,
                member_id=member_id,
                amount_krw=amount,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )
        await self._session.commit()

    async def get(self, order_id: str, *, lock: bool = False) -> SkinSubscriptionCheckoutRow | None:
        statement = select(SkinSubscriptionCheckoutRow).where(
            SkinSubscriptionCheckoutRow.id == order_id
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(statement)

    async def activate(
        self,
        checkout: SkinSubscriptionCheckoutRow,
        member: MemberRow,
        payment_key: str,
        until: datetime,
    ) -> None:
        member.skin_subscription_until = until
        checkout.payment_key = payment_key
        checkout.activated_until = until
        await self._session.commit()
