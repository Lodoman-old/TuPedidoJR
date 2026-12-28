from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class ReviewCreate(BaseModel):
    order_id: str
    restaurant_id: str | None = None
    delivery_person_id: str | None = None
    rating: int = Field(..., ge=1, le=5)
    comment: str | None = Field(default=None, max_length=1000)
    photos: list[str] = Field(default_factory=list, max_length=6)


class ReviewReplyIn(BaseModel):
    reply: str = Field(..., min_length=2, max_length=1000)


class ReviewOut(BaseModel):
    id: UUID
    order_id: UUID
    user_id: UUID
    restaurant_id: UUID | None
    delivery_person_id: UUID | None
    rating: int
    comment: str | None
    photos: list[str] = Field(default_factory=list)
    reply: str | None = None
    replied_at: datetime | None = None
    attended_at: datetime | None = None
    author: str | None = None
    points_awarded: int = 0
    created_at: datetime

    class Config:
        from_attributes = True
