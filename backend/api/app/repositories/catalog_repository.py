import hashlib
import json
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Date, Select, Text, and_, cast, delete, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ar_palette import catalog_color_family
from app.core.config import get_settings
from app.models import (
    LookItemRow,
    LookRow,
    ProductRow,
    ShadeRow,
    StoreRow,
    YtCatalogProductLinkRow,
)
from app.models.admin import ProductAdminStateRow
from app.models.raw_oliveyoung import (
    RawOyCategoryRow,
    RawOyProductRow,
    RawOyReviewAiFeatureRow,
    RawOyReviewSummaryRow,
)
from app.models.skincare import SkincareServingRow
from app.schemas.catalog import CatalogBundle, CelebLook, LookItem, Product, Shade, Store
from app.schemas.product_consultation import ProductFacts, ProductReviewFact
from app.schemas.skincare import SkincareSnapshot


@dataclass(frozen=True)
class ProductDiscoveryCandidate:
    product_id: str
    category: str
    registered_on: date | None
    is_new: bool | None
    rating_avg: float | None
    review_count: int | None
    review_collected_on: date | None


def build_search_text(product: Product) -> str:
    parts = [
        product.brand,
        product.name,
        product.name_ko,
        product.description,
        *product.tags,
        *(s.name for s in product.shades),
    ]
    return " ".join(parts).lower()


def _product(row: ProductRow) -> Product:
    return Product(
        id=row.id,
        brand=row.brand,
        name=row.name,
        name_ko=row.name_ko,
        category=row.category,
        makeup_zone=row.makeup_zone,
        texture=row.texture,
        price_krw=row.price_krw,
        volume=row.volume,
        shades=[
            Shade(
                id=s.id,
                name=s.name,
                hex=s.hex,
                measure_method=s.measure_method,
                color_source=s.color_source,
                color_confidence=s.color_confidence,
                finish=s.finish,
                color_family=(
                    catalog_color_family(s.hex, s.measure_method, s.color_source)
                    if (row.category, row.makeup_zone) in {("lip", "lip"), ("cheek", "blush")}
                    else None
                ),
            )
            for s in row.shades
        ],
        description=row.description,
        key_ingredients=row.key_ingredients,
        tags=row.tags,
        image_url=row.image_url,
        search_keyword=row.search_keyword,
    )


def _look(row: LookRow) -> CelebLook:
    return CelebLook(
        id=row.id,
        title=row.title,
        inspiration=row.inspiration,
        description=row.description,
        thumbnail_url=row.thumbnail_url,
        tutorial_query=row.tutorial_query,
        items=[
            LookItem(product_id=i.product_id, shade_id=i.shade_id, step=i.step) for i in row.items
        ],
        makeup=row.makeup,
        tags=row.tags,
    )


def _store(row: StoreRow) -> Store:
    return Store(
        id=row.id,
        name=row.name,
        address=row.address,
        district=row.district,
        lat=row.lat,
        lng=row.lng,
        hours=row.hours,
        phone=row.phone,
        pickup_available=row.pickup_available,
    )


def _visible_products(stmt: Select) -> Select:
    if not get_settings().admin_enabled:
        return stmt
    hidden_ids = select(ProductAdminStateRow.product_id).where(
        ProductAdminStateRow.is_visible.is_(False)
    )
    return stmt.where(~ProductRow.id.in_(hidden_ids))


class CatalogRepository:
    """PostgreSQL access for products, looks and stores. Keeps ORM rows internal."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def consultation_skincare_snapshot(self):
        row = await self._session.get(SkincareServingRow, 1)
        return SkincareSnapshot.model_validate(row.payload) if row else None

    async def consultation_facts(self, request):
        raw, review = RawOyProductRow, RawOyReviewAiFeatureRow
        latest = (
            select(func.max(review.collected_at))
            .where(review.goods_no == raw.goods_no)
            .correlate(raw)
            .scalar_subquery()
        )
        stmt = _visible_products(
            select(ProductRow, raw.product_url, review)
            .join(raw, ProductRow.id == func.concat("oy-", func.lower(raw.goods_no)))
            .join(review, and_(review.goods_no == raw.goods_no, review.collected_at == latest))
            .where(
                ProductRow.category == request.category,
                raw.delisted_at.is_(None),
                review.description.is_not(None),
                review.description != "",
            )
        )
        if request.product_ids is not None:
            stmt = stmt.where(ProductRow.id.in_(request.product_ids))
        if request.max_price_krw is not None:
            stmt = stmt.where(
                ProductRow.price_krw > 0, ProductRow.price_krw <= request.max_price_krw
            )
        if request.product_type:
            label = {"foundation": "파운데이션", "cushion": "쿠션"}[request.product_type]
            stmt = stmt.join(
                RawOyCategoryRow,
                raw.category_no == RawOyCategoryRow.category_no,
            ).where(
                raw.std_category_code == label,
                RawOyCategoryRow.category_name == label,
            )
        for word in request.query.lower().split():
            stmt = stmt.where(
                func.lower(ProductRow.brand + " " + ProductRow.name).contains(
                    word,
                    autoescape=True,
                )
            )
        # At most 72 reviewed rows, then six products/six facts per product.
        rows = (
            await self._session.execute(
                stmt.order_by(
                    ProductRow.price_krw,
                    ProductRow.id,
                    review.seq,
                )
                .limit(72)
                .execution_options(autoflush=False)
            )
        ).all()
        products = {}
        for product, url, fact in rows:
            if not url or not url.startswith("https://"):
                continue
            if product.id not in products:
                if len(products) >= request.limit:
                    continue
                products[product.id] = ProductFacts(product=_product(product), facts=[])
            target = products[product.id]
            if len(target.facts) >= 6:
                continue
            version = hashlib.sha256(
                json.dumps(
                    [
                        product.id,
                        fact.seq,
                        fact.collected_at.isoformat(),
                        fact.title,
                        fact.description,
                        url,
                    ],
                    ensure_ascii=False,
                ).encode()
            ).hexdigest()
            target.facts.append(
                ProductReviewFact(
                    evidence_id="review:" + version,
                    product_id=product.id,
                    title=fact.title or "",
                    text=fact.description,
                    source=url,
                    source_version=version,
                    collected_at=fact.collected_at,
                )
            )
        return list(products.values())

    async def search_products(
        self,
        terms: list[str],
        category: str | None = None,
        ids: list[str] | None = None,
        tags: list[str] | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Product]:
        """`tags` matches products carrying any of them; an empty list matches nothing."""
        stmt = _visible_products(select(ProductRow).order_by(ProductRow.position, ProductRow.id))
        if ids is not None:
            stmt = stmt.where(ProductRow.id.in_(ids))
        if category:
            stmt = stmt.where(ProductRow.category == category)
        if tags is not None:
            stmt = stmt.where(ProductRow.tags.has_any(cast(tags, ARRAY(Text))))
        for term in terms:
            stmt = stmt.where(ProductRow.search_text.contains(term.lower(), autoescape=True))
        if limit is not None:
            stmt = stmt.limit(limit).offset(offset)
        rows = (await self._session.scalars(stmt)).all()
        return [_product(r) for r in rows]

    async def discovery_candidates(self) -> list[ProductDiscoveryCandidate]:
        source = RawOyProductRow
        review = RawOyReviewSummaryRow
        stmt = (
            select(
                ProductRow.id,
                ProductRow.category,
                cast(source.registered_at, Date),
                source.is_new,
                review.rating_avg,
                review.review_count,
                cast(review.collected_at, Date),
            )
            .select_from(ProductRow)
            .join(source, ProductRow.id == func.concat("oy-", func.lower(source.goods_no)))
            .outerjoin(review, and_(review.goods_no == source.goods_no, review.is_latest.is_(True)))
            .where(source.delisted_at.is_(None))
        )
        rows = await self._session.execute(_visible_products(stmt))
        return [ProductDiscoveryCandidate(*row) for row in rows]

    async def option_search_candidates(self, query, category, ids, limit, *, product_type=None):
        stmt = select(ProductRow).order_by(ProductRow.position, ProductRow.id)
        if category:
            stmt = stmt.where(ProductRow.category == category)
        if ids is not None:
            stmt = stmt.where(ProductRow.id.in_(ids))
        if product_type is not None:
            label = {"foundation": "파운데이션", "cushion": "쿠션"}[product_type]
            product_ids = (
                select(func.concat("oy-", func.lower(RawOyProductRow.goods_no)))
                .join(RawOyCategoryRow, RawOyCategoryRow.category_no == RawOyProductRow.category_no)
                .where(
                    RawOyProductRow.std_category_code == label,
                    RawOyCategoryRow.category_name == label,
                    RawOyProductRow.delisted_at.is_(None),
                )
            )
            stmt = stmt.where(ProductRow.id.in_(product_ids))
        for word in query.lower().split():
            # Search identity, never descriptions which could swallow requested predicates.
            identity = ProductRow.brand + " " + ProductRow.name + " " + ProductRow.name_ko
            stmt = stmt.where(func.lower(identity).contains(word, autoescape=True))
        count = await self._session.scalar(
            select(func.count()).select_from(stmt.order_by(None).subquery())
        )
        rows = (await self._session.scalars(stmt.limit(limit))).all()
        return [_product(row) for row in rows], count

    async def get_product(self, product_id: str) -> Product | None:
        if get_settings().admin_enabled:
            state = await self._session.get(ProductAdminStateRow, product_id)
            if state and not state.is_visible:
                return None
        row = await self._session.get(ProductRow, product_id)
        return _product(row) if row else None

    async def list_looks(self) -> list[CelebLook]:
        stmt = select(LookRow).order_by(LookRow.position, LookRow.id)
        return [_look(r) for r in (await self._session.scalars(stmt)).all()]

    async def get_look(self, look_id: str) -> CelebLook | None:
        row = await self._session.get(LookRow, look_id)
        return _look(row) if row else None

    async def list_stores(self) -> list[Store]:
        stmt = select(StoreRow).order_by(StoreRow.position, StoreRow.id)
        return [_store(r) for r in (await self._session.scalars(stmt)).all()]

    async def replace_catalog(self, bundle: CatalogBundle) -> None:
        """Replaces the whole catalog in one transaction (seed/import)."""
        async with self._session.begin():
            admin_exists = await self._session.scalar(
                text("SELECT to_regclass('public.product_admin_state') IS NOT NULL")
            )
            admin_states = []
            if admin_exists:
                # Same lock as paid/cancel/state edits: snapshot the latest stock.
                await self._session.execute(text("SELECT pg_advisory_xact_lock(7284732)"))
                admin_states = (
                    (
                        await self._session.execute(
                            select(
                                ProductAdminStateRow.product_id,
                                ProductAdminStateRow.is_visible,
                                ProductAdminStateRow.stock,
                                ProductAdminStateRow.updated_by,
                                ProductAdminStateRow.updated_at,
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
            # Product rows are deleted and recreated below. Preserve reviewed source
            # links across that full replacement so the DB cascade does not erase them.
            link_table_exists = await self._session.scalar(
                text("SELECT to_regclass('public.yt_catalog_product_link') IS NOT NULL")
            )
            yt_catalog_links = []
            if link_table_exists:
                yt_catalog_links = (
                    await self._session.execute(
                        select(
                            YtCatalogProductLinkRow.source_yt_product_id,
                            YtCatalogProductLinkRow.serving_product_id,
                            YtCatalogProductLinkRow.link_type,
                            YtCatalogProductLinkRow.evidence_url,
                        )
                    )
                ).all()
            # A full catalog replacement invalidates the old recommendation projection.
            await self._session.execute(delete(SkincareServingRow))
            for table in (LookItemRow, LookRow, ShadeRow, ProductRow, StoreRow):
                await self._session.execute(delete(table))
            for pos, p in enumerate(bundle.products):
                self._session.add(
                    ProductRow(
                        id=p.id,
                        position=pos,
                        brand=p.brand,
                        name=p.name,
                        name_ko=p.name_ko,
                        category=p.category,
                        makeup_zone=p.makeup_zone,
                        texture=p.texture,
                        price_krw=p.price_krw,
                        volume=p.volume,
                        description=p.description,
                        key_ingredients=p.key_ingredients,
                        tags=p.tags,
                        image_url=p.image_url,
                        search_keyword=p.search_keyword,
                        search_text=build_search_text(p),
                        shades=[
                            ShadeRow(
                                id=s.id,
                                position=i,
                                name=s.name,
                                hex=s.hex,
                                measure_method=s.measure_method,
                                color_source=s.color_source,
                                color_confidence=s.color_confidence,
                                finish=s.finish,
                            )
                            for i, s in enumerate(p.shades)
                        ],
                    )
                )
            await self._session.flush()
            live_ids = {p.id for p in bundle.products}
            for state in admin_states:
                if state["product_id"] in live_ids:
                    self._session.add(ProductAdminStateRow(**dict(state)))
            for link in yt_catalog_links:
                self._session.add(
                    YtCatalogProductLinkRow(
                        source_yt_product_id=link.source_yt_product_id,
                        serving_product_id=link.serving_product_id,
                        link_type=link.link_type,
                        evidence_url=link.evidence_url,
                    )
                )
            for pos, look in enumerate(bundle.looks):
                self._session.add(
                    LookRow(
                        id=look.id,
                        position=pos,
                        title=look.title,
                        inspiration=look.inspiration,
                        description=look.description,
                        thumbnail_url=look.thumbnail_url,
                        tutorial_query=look.tutorial_query,
                        makeup=look.makeup.model_dump(mode="json", by_alias=True),
                        tags=look.tags,
                        items=[
                            LookItemRow(
                                position=i,
                                product_id=it.product_id,
                                shade_id=it.shade_id,
                                step=it.step,
                            )
                            for i, it in enumerate(look.items)
                        ],
                    )
                )
            for pos, s in enumerate(bundle.stores):
                self._session.add(
                    StoreRow(
                        id=s.id,
                        position=pos,
                        name=s.name,
                        address=s.address,
                        district=s.district,
                        lat=s.lat,
                        lng=s.lng,
                        hours=s.hours,
                        phone=s.phone,
                        pickup_available=s.pickup_available,
                    )
                )
            await self._session.flush()
            await self._session.execute(
                text(
                    """
                    UPDATE raw_oy_product AS raw
                    SET is_in_catalog = EXISTS (
                        SELECT 1 FROM products AS product
                        WHERE product.id = 'oy-' || lower(raw.goods_no)
                    )
                    """
                )
            )
