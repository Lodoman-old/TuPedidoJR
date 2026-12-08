from sqlalchemy import Column, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class IntegrationBusiness(TimestampMixin, Base):
    """Mapea un negocio externo (por ejemplo BEKA) con un negocio local."""

    __tablename__ = "integration_businesses"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "external_id",
            name="uq_integration_businesses_provider_external",
        ),
    )

    provider = Column(String(20), default="beka", nullable=False, index=True)
    external_id = Column(String(100), nullable=False, index=True)
    restaurant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
