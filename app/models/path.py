from datetime import datetime, timezone
from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from app.core.database import Base


class Path(Base):
    __tablename__ = "paths"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String, unique=True, index=True, nullable=False)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=False)
    category = Column(String, index=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    steps = relationship(
        "PathStep",
        back_populates="path",
        cascade="all, delete-orphan",
        order_by="PathStep.step_order",
    )


class PathStep(Base):
    __tablename__ = "path_steps"
    __table_args__ = (
        UniqueConstraint("path_id", "step_order", name="uq_path_step_order"),
    )

    id = Column(Integer, primary_key=True, index=True)
    path_id = Column(Integer, ForeignKey("paths.id"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    step_order = Column(Integer, nullable=False)

    path = relationship("Path", back_populates="steps")
    product = relationship("Product")
