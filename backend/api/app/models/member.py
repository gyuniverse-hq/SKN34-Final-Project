from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class MemberRow(Base):
    """Backend record of a Supabase user. The account itself (email, password) stays in Supabase."""

    __tablename__ = "members"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_ar_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    skin_trial_run: Mapped[str | None] = mapped_column(String(128))
    skin_subscription_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    terms_version: Mapped[str] = mapped_column(String(32))
    terms_agreed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SkinSubscriptionCheckoutRow(Base):
    __tablename__ = "skin_subscription_checkouts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_id: Mapped[str] = mapped_column(ForeignKey("members.id", ondelete="CASCADE"), index=True)
    amount_krw: Mapped[int]
    token_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payment_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    activated_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
