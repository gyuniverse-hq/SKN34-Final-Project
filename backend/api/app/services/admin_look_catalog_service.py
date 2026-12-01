"""Admin look catalog list and publish/position updates."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.errors import ApiError
from app.core.observability import request_id_var
from app.models.idol_look import MakeupLookRow, YoutubeVideoRow
from app.repositories.admin_repository import AdminRepository
from app.schemas.admin import LookCatalogItem, LookCatalogPage, LookCatalogPatch


class AdminLookCatalogService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = AdminRepository(session)

    async def list_looks(
        self,
        *,
        published: bool | None,
        look_type: str | None,
        cursor: str | None,
        limit: int,
    ) -> LookCatalogPage:
        stmt = (
            select(
                MakeupLookRow.id,
                YoutubeVideoRow.video_id,
                YoutubeVideoRow.title,
                MakeupLookRow.look_type,
                MakeupLookRow.style_group,
                MakeupLookRow.style_tag,
                MakeupLookRow.catalog_title,
                MakeupLookRow.catalog_position,
                MakeupLookRow.catalog_link_status,
                MakeupLookRow.is_catalog_published,
            )
            .join(YoutubeVideoRow, YoutubeVideoRow.id == MakeupLookRow.video_id)
            .order_by(MakeupLookRow.id)
        )
        if published is not None:
            stmt = stmt.where(MakeupLookRow.is_catalog_published.is_(published))
        if look_type:
            stmt = stmt.where(MakeupLookRow.look_type == look_type)
        if cursor:
            stmt = stmt.where(MakeupLookRow.id > cursor)
        rows = (await self.session.execute(stmt.limit(limit + 1))).all()
        page = rows[:limit]
        items = [
            LookCatalogItem(
                look_id=row.id,
                youtube_id=row.video_id,
                video_title=row.title,
                look_type=row.look_type,
                style_group=row.style_group,
                style_tag=row.style_tag,
                catalog_title=row.catalog_title,
                catalog_position=row.catalog_position,
                catalog_link_status=row.catalog_link_status,
                is_catalog_published=row.is_catalog_published,
            )
            for row in page
        ]
        next_cursor = page[-1].id if len(rows) > limit else None
        return LookCatalogPage(items=items, next_cursor=next_cursor)

    async def patch(self, look_id: str, body: LookCatalogPatch, actor_id: str) -> LookCatalogItem:
        row = await self.session.get(MakeupLookRow, look_id)
        if row is None:
            raise ApiError(404, "Look not found", "not_found")
        before = {
            "isCatalogPublished": row.is_catalog_published,
            "catalogPosition": row.catalog_position,
        }
        values: dict = {}
        if body.is_catalog_published is not None:
            if body.is_catalog_published and (
                not row.look_type
                or not (row.catalog_title or "").strip()
                or row.catalog_position is None
            ):
                raise ApiError(
                    409,
                    "Look needs type, title, and position before publish",
                    "catalog_incomplete",
                )
            values["is_catalog_published"] = body.is_catalog_published
        if body.catalog_position is not None:
            values["catalog_position"] = body.catalog_position
        async with self.repo.transaction():
            await self.session.execute(
                update(MakeupLookRow).where(MakeupLookRow.id == look_id).values(**values)
            )
            self.repo.audit(
                actor_id,
                "look_catalog_patch",
                "makeup_look",
                look_id,
                before,
                values,
                request_id_var.get() or "admin-console",
            )
        refreshed = await self.session.get(MakeupLookRow, look_id)
        video = await self.session.get(YoutubeVideoRow, refreshed.video_id) if refreshed else None
        if refreshed is None or video is None:
            raise ApiError(404, "Look not found after update", "not_found")
        return LookCatalogItem(
            look_id=refreshed.id,
            youtube_id=video.video_id,
            video_title=video.title,
            look_type=refreshed.look_type,
            style_group=refreshed.style_group,
            style_tag=refreshed.style_tag,
            catalog_title=refreshed.catalog_title,
            catalog_position=refreshed.catalog_position,
            catalog_link_status=refreshed.catalog_link_status,
            is_catalog_published=refreshed.is_catalog_published,
        )


def get_admin_look_catalog_service(
    session: AsyncSession = Depends(get_session),
) -> AdminLookCatalogService:
    return AdminLookCatalogService(session)
