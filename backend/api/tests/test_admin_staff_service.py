from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.errors import ApiError
from app.services.admin_staff_service import AdminStaffService


@pytest.mark.anyio
async def test_blocks_removing_last_admin(monkeypatch):
    service = AdminStaffService(MagicMock())
    service.repo = MagicMock()
    service.repo.transaction = MagicMock()
    service.repo.transaction.return_value.__aenter__ = AsyncMock(return_value=None)
    service.repo.transaction.return_value.__aexit__ = AsyncMock(return_value=None)
    service.repo.catalog_lock = AsyncMock()
    service.repo.member_exists = AsyncMock(return_value=True)
    service.repo.role = AsyncMock(return_value=MagicMock(role="admin"))
    service.repo.count_admins = AsyncMock(return_value=1)

    with pytest.raises(ApiError) as raised:
        await service.set_role("u1", None, {"userId": "u1", "role": "admin"})
    assert raised.value.code == "last_admin"
