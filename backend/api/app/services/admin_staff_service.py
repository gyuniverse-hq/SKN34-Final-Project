"""Staff role grant/revoke for the admin console (promoted from the operator job)."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.errors import ApiError
from app.core.observability import request_id_var
from app.repositories.admin_repository import AdminRepository
from app.schemas.admin import Role, StaffListItem


class AdminStaffService:
    def __init__(self, session: AsyncSession):
        self.repo = AdminRepository(session)

    async def list_staff(self) -> list[StaffListItem]:
        rows = await self.repo.list_staff()
        return [
            StaffListItem(user_id=row.user_id, role=row.role, created_at=row.created_at)
            for row in rows
        ]

    async def set_role(self, user_id: str, role: Role | None, actor: dict) -> StaffListItem | None:
        if (
            user_id == actor["userId"]
            and role != "admin"
            and await self.repo.count_admins() <= 1
        ):
            raise ApiError(409, "Cannot remove the last admin", "last_admin")
        async with self.repo.transaction():
            await self.repo.catalog_lock()
            if not await self.repo.member_exists(user_id):
                raise ApiError(404, "Member must accept terms first", "not_found")
            previous = await self.repo.role(user_id)
            before = {"role": previous.role} if previous else None
            if role is None and previous is None:
                raise ApiError(404, "Staff role not found", "not_found")
            if (
                previous
                and previous.role == "admin"
                and role != "admin"
                and await self.repo.count_admins() <= 1
            ):
                raise ApiError(409, "Cannot remove the last admin", "last_admin")
            await self.repo.set_role(user_id, role, created_by=actor["userId"])
            self.repo.audit(
                actor["userId"],
                "staff_role_revoke" if role is None else "staff_role_grant",
                "staff",
                user_id,
                before,
                {"role": role},
                request_id_var.get() or "admin-console",
            )
            row = await self.repo.role(user_id)
        if row is None:
            return None
        return StaffListItem(user_id=row.user_id, role=row.role, created_at=row.created_at)


def get_admin_staff_service(session: AsyncSession = Depends(get_session)) -> AdminStaffService:
    return AdminStaffService(session)
