import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.constants import OrderStatus
from app.db.session import get_db
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.review import Review
from app.models.user import User
from app.schemas.review import ReviewCreate, ReviewOut, ReviewReplyIn
from app.services import push_service
from app.services.loyalty_service import award_review_points
from app.services.restaurant_access import MANAGE_ROLES, have_role

router = APIRouter()


def _author_name(value: str | None) -> str:
    parts = str(value or "").strip().split()
    if not parts:
        return "Cliente"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def _clean_photos(photos: list[str] | None) -> list[str]:
    result = []
    for url in photos or []:
        value = str(url or "").strip()
        if not value or len(value) > 500:
            continue
        if not value.startswith(("/static/", "http://", "https://")):
            continue
        if value not in result:
            result.append(value)
        if len(result) >= 6:
            break
    return result


def _review_out(
    review: Review, author: str | None = None, points_awarded: int = 0
) -> dict:
    return {
        "id": review.id,
        "order_id": review.order_id,
        "user_id": review.user_id,
        "restaurant_id": review.restaurant_id,
        "delivery_person_id": review.delivery_person_id,
        "rating": int(review.rating),
        "comment": review.comment,
        "photos": list(review.photos or []),
        "reply": review.reply,
        "replied_at": review.replied_at,
        "attended_at": review.attended_at,
        "author": author,
        "points_awarded": int(points_awarded or 0),
        "created_at": review.created_at,
    }


@router.post("", response_model=ReviewOut, status_code=201)
async def create_review(
    body: ReviewCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Order).where(Order.id == body.order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes calificar este pedido")
    if order.status != OrderStatus.DELIVERED:
        raise HTTPException(status_code=400, detail="Solo puedes calificar pedidos entregados")

    if body.restaurant_id and str(body.restaurant_id) != str(order.restaurant_id):
        raise HTTPException(status_code=400, detail="El restaurante no corresponde a este pedido")
    if body.delivery_person_id and (
        order.delivery_person_id is None
        or str(body.delivery_person_id) != str(order.delivery_person_id)
    ):
        raise HTTPException(status_code=400, detail="El repartidor no corresponde a este pedido")

    existing_stmt = select(Review).where(
        Review.order_id == order.id, Review.user_id == current_user.id
    )
    if body.restaurant_id:
        existing_stmt = existing_stmt.where(Review.restaurant_id == body.restaurant_id)
    if body.delivery_person_id:
        existing_stmt = existing_stmt.where(Review.delivery_person_id == body.delivery_person_id)
    existing = await db.execute(existing_stmt)
    if existing.scalars().first():
        if body.restaurant_id:
            raise HTTPException(status_code=400, detail="Ya calificaste este restaurante")
        if body.delivery_person_id:
            raise HTTPException(status_code=400, detail="Ya calificaste a este repartidor")
        raise HTTPException(status_code=400, detail="Ya calificaste este pedido")

    review = Review(
        order_id=order.id,
        user_id=current_user.id,
        restaurant_id=body.restaurant_id,
        delivery_person_id=body.delivery_person_id,
        rating=body.rating,
        comment=(body.comment or "").strip() or None,
        photos=_clean_photos(body.photos),
    )
    db.add(review)
    await db.flush()

    if body.restaurant_id:
        await _update_avg_rating(db, Restaurant, body.restaurant_id)

    if body.delivery_person_id:
        await _update_avg_rating(db, DeliveryPerson, body.delivery_person_id)

    points_awarded = await award_review_points(db, order, current_user)

    await db.commit()
    await db.refresh(review)
    if body.restaurant_id:
        push_service.schedule_business_review(str(review.id))
    return _review_out(
        review,
        _author_name(current_user.name),
        points_awarded=points_awarded,
    )


async def _update_avg_rating(db, model_cls, entity_id: str):
    if model_cls == Restaurant:
        filter_col = Review.restaurant_id
    else:
        filter_col = Review.delivery_person_id
    result = await db.execute(select(Review.rating).where(filter_col == entity_id))
    ratings = result.scalars().all()
    if ratings:
        avg = round(sum(ratings) / len(ratings), 1)
        entity = (await db.execute(select(model_cls).where(model_cls.id == entity_id))).scalar_one()
        entity.rating = avg


@router.get("/order/{order_id}", response_model=list[ReviewOut])
async def get_order_reviews(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Review).where(
            Review.order_id == order_id,
            Review.user_id == current_user.id,
        )
    )
    return [_review_out(review, _author_name(current_user.name)) for review in result.scalars().all()]


@router.get("/restaurant/{restaurant_id}", response_model=list[ReviewOut])
async def get_restaurant_reviews(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Review, User.name)
        .join(User, User.id == Review.user_id)
        .where(Review.restaurant_id == restaurant_id)
        .order_by(Review.created_at.desc())
    )
    return [
        _review_out(review, _author_name(name))
        for review, name in result.all()
    ]


@router.get("/delivery/{delivery_person_id}", response_model=list[ReviewOut])
async def get_delivery_reviews(
    delivery_person_id: str,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Review).where(Review.delivery_person_id == delivery_person_id).order_by(Review.created_at.desc())
    )
    return [_review_out(review, None) for review in result.scalars().all()]


async def _managed_review(
    db: AsyncSession, review_id: str, current_user: User
) -> Review:
    try:
        review_uuid = uuid.UUID(review_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reseña no encontrada") from None
    review = await db.get(Review, review_uuid)
    if not review or not review.restaurant_id:
        raise HTTPException(status_code=404, detail="Reseña no encontrada")
    if not await have_role(db, review.restaurant_id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No puedes gestionar esta reseña")
    return review


async def _review_response(db: AsyncSession, review: Review) -> dict:
    author = await db.scalar(select(User.name).where(User.id == review.user_id))
    return _review_out(review, _author_name(author))


@router.post("/{review_id}/reply", response_model=ReviewOut)
async def reply_review(
    review_id: str,
    body: ReviewReplyIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    review = await _managed_review(db, review_id, current_user)
    reply = body.reply.strip()
    if len(reply) < 2:
        raise HTTPException(status_code=400, detail="Escribe una respuesta")
    now = datetime.now(timezone.utc)
    review.reply = reply
    review.replied_at = now
    review.replied_by = current_user.id
    if not review.attended_at:
        review.attended_at = now
        review.attended_by = current_user.id
    await db.commit()
    await db.refresh(review)
    return await _review_response(db, review)


@router.post("/{review_id}/attend", response_model=ReviewOut)
async def attend_review(
    review_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    review = await _managed_review(db, review_id, current_user)
    if not review.attended_at:
        review.attended_at = datetime.now(timezone.utc)
        review.attended_by = current_user.id
        await db.commit()
        await db.refresh(review)
    return await _review_response(db, review)


@router.delete("/{review_id}/attend", response_model=ReviewOut)
async def reopen_review(
    review_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    review = await _managed_review(db, review_id, current_user)
    if review.attended_at:
        review.attended_at = None
        review.attended_by = None
        await db.commit()
        await db.refresh(review)
    return await _review_response(db, review)
