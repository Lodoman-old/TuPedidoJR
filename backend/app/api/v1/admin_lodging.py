from decimal import Decimal

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.rental_booking import RentalBooking
from app.models.restaurant import Restaurant
from app.models.user import User

router = APIRouter()


@router.get("/lodging/bookings")
async def admin_lodging_bookings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    rows = list((await db.execute(
        select(RentalBooking)
        .where(RentalBooking.booking_kind == "lodging")
        .order_by(RentalBooking.start_at.desc())
        .limit(300)
    )).scalars().all())
    names = {
        str(row.id): row.name
        for row in (await db.execute(
            select(Restaurant).where(Restaurant.id.in_({row.restaurant_id for row in rows}))
        )).scalars().all()
    } if rows else {}
    items = []
    totals = {
        "sales": Decimal("0"),
        "client_fees": Decimal("0"),
        "business_fees": Decimal("0"),
        "credit": Decimal("0"),
        "debt": Decimal("0"),
    }
    for booking in rows:
        subtotal = sum(((item.subtotal or Decimal("0")) for item in booking.items), Decimal("0"))
        subtotal += sum(((extra.subtotal or Decimal("0")) for extra in booking.extras), Decimal("0"))
        platform_fee = booking.platform_fee or Decimal("0")
        business_fee = booking.business_fee or Decimal("0")
        client_fee = max(platform_fee - business_fee, Decimal("0"))
        credit = booking.business_credit or Decimal("0")
        debt = booking.business_debt or Decimal("0")
        if booking.status not in ("cancelled", "no_show"):
            totals["sales"] += subtotal
            totals["client_fees"] += client_fee
            totals["business_fees"] += business_fee
            totals["credit"] += credit
            totals["debt"] += debt
        items.append({
            "id": str(booking.id),
            "restaurant_id": str(booking.restaurant_id),
            "restaurant_name": names.get(str(booking.restaurant_id), "Alojamiento"),
            "client_name": booking.client_name,
            "client_phone": booking.client_phone,
            "start_at": booking.start_at.isoformat() if booking.start_at else None,
            "end_at": booking.end_at.isoformat() if booking.end_at else None,
            "subtotal": str(subtotal.quantize(Decimal("0.01"))),
            "platform_fee": str(platform_fee.quantize(Decimal("0.01"))),
            "client_fee": str(client_fee.quantize(Decimal("0.01"))),
            "business_fee": str(business_fee.quantize(Decimal("0.01"))),
            "net": str((subtotal - business_fee).quantize(Decimal("0.01"))),
            "business_credit": str(credit.quantize(Decimal("0.01"))),
            "business_debt": str(debt.quantize(Decimal("0.01"))),
            "payment_method": booking.payment_method or "cash",
            "payment_status": booking.payment_status,
            "status": booking.status,
            "refund_amount": str((booking.refund_amount or Decimal("0")).quantize(Decimal("0.01"))),
            "payout_settled": bool(booking.lodging_payout_settled),
        })
    return {
        "totals": {key: str(value.quantize(Decimal("0.01"))) for key, value in totals.items()},
        "bookings": items,
    }
