from datetime import date, datetime, timedelta, timezone
from math import inf
from typing import Protocol

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import Cache, get_cache
from app.core.config import get_settings
from app.core.db import get_session
from app.repositories.catalog_repository import CatalogRepository, ProductDiscoveryCandidate
from app.schemas.catalog import (
    CatalogBundle,
    CelebLook,
    DiscoveryChart,
    Product,
    ProductDiscoveryOrder,
    Store,
)
from app.schemas.product_consultation import ProductFactResponse
from app.services.image_service import get_image_service
from app.services.rating_score_service import confidence_adjusted_rating
from app.services.skincare_service import recommend_hybrid

CATALOG_CACHE_PREFIXES = ("products:", "looks")
DISCOVERY_PREVIEW_SIZE = 8
TRENDING_REGISTRATION_DAYS = 60
MIN_REVIEW_AGE_DAYS = 7
KOREA_TIMEZONE = timezone(timedelta(hours=9))

# Rough bounding box of South Korea; catches swapped lat/lng and missing coordinates.
KOREA_LAT = (33.0, 39.0)
KOREA_LNG = (124.0, 132.0)

# Skin concern filter -> product tags (docs/DATA.md). Cosmetic care tags, never medical claims.
CONCERN_TAGS: dict[str, tuple[str, ...]] = {
    "dryness": ("hydrating",),
    "oiliness": ("oil-control",),
    "sensitivity": ("soothing",),
    "blemish": ("blemish-care",),
    "pores": ("pore-care",),
    "pigmentation": ("brightening",),
    "wrinkles": ("firming",),
}

# Exact labels of the existing serving taxonomy; never classify a whole user utterance.
SKINCARE_KIND_LABELS = {
    "토너": "toner",
    "toner": "toner",
    "에센스": "essence",
    "essence": "essence",
    "세럼": "serum",
    "serum": "serum",
    "앰플": "ampoule",
    "ampoule": "ampoule",
    "로션": "lotion",
    "lotion": "lotion",
    "크림": "cream",
    "cream": "cream",
}


def concern_tags(concerns: list[str]) -> list[str]:
    return sorted({tag for c in concerns for tag in CONCERN_TAGS.get(c, ())})


class CatalogStore(Protocol):
    async def consultation_skincare_snapshot(self): ...
    async def consultation_facts(self, request): ...
    async def search_products(
        self,
        terms: list[str],
        category: str | None = None,
        ids: list[str] | None = None,
        tags: list[str] | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Product]: ...
    async def discovery_candidates(self) -> list[ProductDiscoveryCandidate]: ...
    async def get_product(self, product_id: str) -> Product | None: ...
    async def list_looks(self) -> list[CelebLook]: ...
    async def get_look(self, look_id: str) -> CelebLook | None: ...
    async def list_stores(self) -> list[Store]: ...
    async def replace_catalog(self, bundle: CatalogBundle) -> None: ...


class ProductImages(Protocol):
    async def with_live_images(self, products: list[Product]) -> list[Product]: ...


class CatalogService:
    async def consultation_facts(self, request):
        if request.skincare is not None:
            snapshot = await self._store.consultation_skincare_snapshot()
            if snapshot is not None:
                terms = request.query.casefold().split()
                subcategory = SKINCARE_KIND_LABELS.get(request.query.strip().casefold())
                options = [
                    o
                    for o in snapshot.options
                    if (request.product_ids is None or o.product.id in request.product_ids)
                    and (subcategory is None or o.subcategory == subcategory)
                    and all(
                        word in (o.product.name + " " + o.product.name_ko).casefold()
                        for word in terms
                    )
                ]
                snapshot = snapshot.model_copy(update={"options": options})
            return ProductFactResponse(
                products=[],
                recommendation=recommend_hybrid(snapshot, request.skincare),
            )
        rows = await self._store.consultation_facts(request)
        if len(rows) > request.limit or len({r.product.id for r in rows}) != len(rows):
            raise ValueError("Invalid product fact scope")
        for row in rows:
            product = row.product
            if (
                product.category != request.category
                or request.product_ids is not None
                and product.id not in request.product_ids
                or request.max_price_krw is not None
                and not 0 < product.price_krw <= request.max_price_krw
                or any(f.product_id != product.id for f in row.facts)
            ):
                raise ValueError("Product facts outside request scope")
        return ProductFactResponse(products=rows)

    def __init__(
        self,
        store: CatalogStore,
        cache: Cache,
        cache_seconds: int,
        images: ProductImages | None = None,
    ) -> None:
        self._store = store
        self._cache = cache
        self._ttl = cache_seconds
        self._images = images

    async def _with_images(self, products: list[Product]) -> list[Product]:
        return await self._images.with_live_images(products) if self._images else products

    async def list_products(
        self,
        q: str | None = None,
        category: str | None = None,
        ids: list[str] | None = None,
        with_images: bool = True,
        concerns: list[str] | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Product]:
        terms = q.lower().split() if q else []
        id_key = ",".join(ids) if ids is not None else "*"
        tags = concern_tags(concerns) if concerns else None
        tag_key = ",".join(tags) if tags is not None else "*"
        page_key = f"page:{limit}:{offset}:" if limit is not None else ""
        key = f"products:{page_key}{category or ''}:{id_key}:{tag_key}:{' '.join(terms)}"
        if (hit := await self._cache.get_json(key)) is not None:
            products = [Product.model_validate(p) for p in hit]
        else:
            products = await self._store.search_products(
                terms, category, ids, tags, limit=limit, offset=offset
            )
            await self._cache.set_json(
                key, [p.model_dump(mode="json") for p in products], self._ttl
            )
        return await self._with_images(products) if with_images else products

    async def list_products_page(
        self,
        *,
        limit: int,
        offset: int,
        q: str | None = None,
        category: str | None = None,
        ids: list[str] | None = None,
        concerns: list[str] | None = None,
    ) -> tuple[list[Product], bool]:
        products = await self.list_products(
            q=q,
            category=category,
            ids=ids,
            concerns=concerns,
            with_images=False,
            limit=limit + 1,
            offset=offset,
        )
        return await self._with_images(products[:limit]), len(products) > limit

    async def discovery_product_order(self, *, preview: bool = False) -> ProductDiscoveryOrder:
        today = datetime.now(KOREA_TIMEZONE).date()
        key = f"products:discovery:{today.isoformat()}"
        if (hit := await self._cache.get_json(key)) is not None:
            order = ProductDiscoveryOrder.model_validate(hit)
        else:
            order = rank_discovery_products(await self._store.discovery_candidates(), today)
            await self._cache.set_json(key, order.model_dump(mode="json"), self._ttl)
        if not preview:
            return order
        return ProductDiscoveryOrder(
            hot=order.hot[:DISCOVERY_PREVIEW_SIZE],
            makeup=order.makeup[:DISCOVERY_PREVIEW_SIZE],
            skincare=order.skincare[:DISCOVERY_PREVIEW_SIZE],
            new_arrivals=order.new_arrivals[:DISCOVERY_PREVIEW_SIZE],
        )

    async def discovery_chart_page(
        self, chart: DiscoveryChart, *, limit: int, offset: int
    ) -> tuple[list[Product], bool]:
        order = await self.discovery_product_order()
        ids = {"makeup": order.makeup, "skincare": order.skincare, "new": order.new_arrivals}[chart]
        end = offset + limit
        page_ids = ids[offset:end]
        if not page_ids:
            return [], False
        products = {product.id: product for product in await self.list_products(ids=page_ids)}
        return [products[pid] for pid in page_ids if pid in products], end < len(ids)

    async def get_product(self, product_id: str) -> Product | None:
        product = await self._store.get_product(product_id)
        if product is None:
            return None
        [enriched] = await self._with_images([product])
        return enriched

    async def list_looks(self) -> list[CelebLook]:
        if (hit := await self._cache.get_json("looks")) is not None:
            return [CelebLook.model_validate(look) for look in hit]
        looks = await self._store.list_looks()
        await self._cache.set_json("looks", [lk.model_dump(mode="json") for lk in looks], self._ttl)
        return looks

    async def get_look_with_products(self, look_id: str) -> tuple[CelebLook, list[Product]] | None:
        look = await self._store.get_look(look_id)
        if look is None:
            return None
        products = await self.list_products(ids=[i.product_id for i in look.items])
        return look, products

    async def list_pickup_stores(self) -> list[Store]:
        return [s for s in await self._store.list_stores() if s.pickup_available]

    async def import_catalog(self, bundle: CatalogBundle) -> None:
        validate_catalog(bundle)
        await self._store.replace_catalog(bundle)
        # Cached listings would keep serving the old catalog (and feed it to the graph sync).
        for prefix in CATALOG_CACHE_PREFIXES:
            await self._cache.delete_prefix(prefix)


def rank_discovery_products(
    candidates: list[ProductDiscoveryCandidate], today: date
) -> ProductDiscoveryOrder:
    hot: list[tuple[float, float, str]] = []
    makeup: list[tuple[float, int, str]] = []
    skincare: list[tuple[float, int, str]] = []
    new_arrivals: list[tuple[int, float, str]] = []
    for candidate in candidates:
        product_id = candidate.product_id
        count = candidate.review_count or 0
        average = candidate.rating_avg
        rating_key = inf
        if count > 0 and average is not None and 1 <= average <= 5:
            rating_key = -confidence_adjusted_rating(average, count)
            chart_key = (rating_key, -count, product_id)
            if candidate.category in ("lip", "cheek", "eye", "base"):
                makeup.append(chart_key)
            elif candidate.category in ("skincare", "suncare"):
                skincare.append(chart_key)

        registered = candidate.registered_on
        if registered is None or registered > today:
            continue
        if candidate.is_new:
            new_arrivals.append((-registered.toordinal(), rating_key, product_id))

        collected = candidate.review_collected_on
        if (
            count > 0
            and (today - registered).days < TRENDING_REGISTRATION_DAYS
            and collected is not None
            and registered <= collected <= today
        ):
            age = max((collected - registered).days, MIN_REVIEW_AGE_DAYS)
            hot.append((-count / age, rating_key, product_id))

    return ProductDiscoveryOrder(
        hot=[product_id for _, _, product_id in sorted(hot)],
        makeup=[product_id for _, _, product_id in sorted(makeup)],
        skincare=[product_id for _, _, product_id in sorted(skincare)],
        new_arrivals=[product_id for _, _, product_id in sorted(new_arrivals)],
    )


def _unique(ids: list[str], what: str) -> None:
    seen: set[str] = set()
    for i in ids:
        if i in seen:
            raise ValueError(f"duplicate {what} id: {i}")
        seen.add(i)


def validate_catalog(bundle: CatalogBundle) -> None:
    """Integrity rules for imported catalog data (seed files now, crawled data later).

    Hex colors and intensity ranges are already enforced by the schemas.
    """
    _unique([p.id for p in bundle.products], "product")
    _unique([lk.id for lk in bundle.looks], "look")
    _unique([s.id for s in bundle.stores], "store")
    for p in bundle.products:
        if not p.name_ko.strip():
            raise ValueError(f"product {p.id}: Korean name is empty")
        if p.price_krw <= 0:
            raise ValueError(f"product {p.id}: price must be positive")
        _unique([s.id for s in p.shades], f"product {p.id} shade")
        if p.makeup_zone and not p.shades:
            raise ValueError(f"product {p.id}: try-on products need at least one shade")
        if p.makeup_zone and p.texture is None:
            raise ValueError(f"product {p.id}: try-on products need a known texture")

    shades = {p.id: {s.id for s in p.shades} for p in bundle.products}
    for look in bundle.looks:
        for item in look.items:
            if item.product_id not in shades:
                raise ValueError(f"look {look.id}: unknown product {item.product_id}")
            if item.shade_id and item.shade_id not in shades[item.product_id]:
                raise ValueError(f"look {look.id}: unknown shade {item.shade_id}")

    for s in bundle.stores:
        if not (KOREA_LAT[0] < s.lat < KOREA_LAT[1] and KOREA_LNG[0] < s.lng < KOREA_LNG[1]):
            raise ValueError(f"store {s.id}: coordinates are outside Korea")


def catalog_service_for(session: AsyncSession) -> CatalogService:
    return CatalogService(
        CatalogRepository(session),
        get_cache(),
        get_settings().catalog_cache_seconds,
        get_image_service(),
    )


def get_catalog_service(session: AsyncSession = Depends(get_session)) -> CatalogService:
    return catalog_service_for(session)
