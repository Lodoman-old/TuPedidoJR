from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.cash_advance import CashAdvance
from app.models.delivery_payout import DeliveryPayout
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.shipment import Shipment
from app.models.user import User
from app.services.delivery_metrics_service import delivery_metrics
from app.services.delivery_monitor_service import delivery_monitor
from app.services.payout_service import courier_balance, next_payout_date
from app.services.schedule_service import get_timezone, local_today

router = APIRouter()


def _money(value) -> str:
    return f"{float(value or 0):.2f}"


def _serialize_cut(payout: DeliveryPayout) -> dict:
    return {
        "id": str(payout.id),
        "period_start": payout.period_start.isoformat() if payout.period_start else None,
        "period_end": payout.period_end.isoformat() if payout.period_end else None,
        "orders_count": payout.orders_count,
        "total_earnings": _money(payout.total_earnings),
        "total_debt": _money(payout.total_debt),
        "total_advances": _money(payout.total_advances),
        "net_amount": _money(payout.net_amount),
        "direction": payout.direction,
        "payout_method": payout.payout_method,
        "confirmation_code": payout.confirmation_code,
        "status": payout.status,
        "paid_at": payout.paid_at.isoformat() if payout.paid_at else None,
        "notes": payout.notes,
        "created_at": payout.created_at.isoformat() if payout.created_at else None,
    }


@router.get("/delivery/monitor")
async def get_delivery_monitor(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    return await delivery_monitor(db)


@router.get("/delivery/metrics")
async def get_delivery_metrics(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    courier_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    return await delivery_metrics(
        db,
        date_from=date_from,
        date_to=date_to,
        courier_id=courier_id,
    )


@router.get("/delivery/cuts")
async def delivery_cuts(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    courier_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    today = await local_today(db)
    date_to = date_to or today
    date_from = date_from or (date_to - timedelta(days=29))
    if date_from > date_to:
        raise HTTPException(
            status_code=400,
            detail="La fecha inicial no puede ser mayor a la final",
        )
    tz = await get_timezone(db)
    start = datetime.combine(date_from, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(
        date_to + timedelta(days=1), time.min, tzinfo=tz
    ).astimezone(timezone.utc)

    stmt = (
        select(DeliveryPerson, User)
        .join(User, User.id == DeliveryPerson.user_id)
        .order_by(User.name)
    )
    if courier_id:
        try:
            courier_uuid = uuid.UUID(courier_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Repartidor inválido") from None
        stmt = stmt.where(DeliveryPerson.id == courier_uuid)
    couriers = (await db.execute(stmt)).all()
    courier_ids = [dp.id for dp, _user in couriers]
    if not courier_ids:
        return {
            "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            "totals": {},
            "couriers": [],
        }

    orders = list(
        (
            await db.execute(
                select(Order).where(
                    Order.delivery_person_id.in_(courier_ids),
                    Order.status == "delivered",
                    Order.delivered_at >= start,
                    Order.delivered_at < end,
                )
            )
        ).scalars().all()
    )
    shipments = list(
        (
            await db.execute(
                select(Shipment).where(
                    Shipment.delivery_person_id.in_(courier_ids),
                    Shipment.status.in_(("delivered", "failed")),
                    or_(
                        and_(
                            Shipment.delivered_at >= start,
                            Shipment.delivered_at < end,
                        ),
                        and_(
                            Shipment.delivered_at.is_(None),
                            Shipment.created_at >= start,
                            Shipment.created_at < end,
                        ),
                    ),
                )
            )
        ).scalars().all()
    )
    advances = list(
        (
            await db.execute(
                select(CashAdvance).where(
                    CashAdvance.delivery_person_id.in_(courier_ids),
                    CashAdvance.taken_at >= start,
                    CashAdvance.taken_at < end,
                    CashAdvance.status != "cancelled",
                )
            )
        ).scalars().all()
    )
    cuts = list(
        (
            await db.execute(
                select(DeliveryPayout).where(
                    DeliveryPayout.delivery_person_id.in_(courier_ids),
                    DeliveryPayout.period_start <= date_to,
                    DeliveryPayout.period_end >= date_from,
                )
            )
        ).scalars().all()
    )

    orders_by_courier: dict[str, list[Order]] = {}
    for order in orders:
        orders_by_courier.setdefault(str(order.delivery_person_id), []).append(order)
    shipments_by_courier: dict[str, list[Shipment]] = {}
    for shipment in shipments:
        shipments_by_courier.setdefault(str(shipment.delivery_person_id), []).append(shipment)
    advances_by_courier: dict[str, list[CashAdvance]] = {}
    for advance in advances:
        advances_by_courier.setdefault(str(advance.delivery_person_id), []).append(advance)
    cuts_by_courier: dict[str, list[DeliveryPayout]] = {}
    for cut in cuts:
        cuts_by_courier.setdefault(str(cut.delivery_person_id), []).append(cut)

    totals = {
        "orders": 0,
        "cash_collected": Decimal("0.00"),
        "earnings": Decimal("0.00"),
        "tips": Decimal("0.00"),
        "debt_generated": Decimal("0.00"),
        "shipment_earnings": Decimal("0.00"),
        "shipment_cash": Decimal("0.00"),
        "advances": Decimal("0.00"),
        "cuts": 0,
        "cuts_net": Decimal("0.00"),
        "cuts_paid": Decimal("0.00"),
        "cuts_pending": Decimal("0.00"),
    }
    rows = []
    for dp, user in couriers:
        dp_key = str(dp.id)
        balance = await courier_balance(db, dp)
        period_orders = orders_by_courier.get(dp_key, [])
        period_shipments = shipments_by_courier.get(dp_key, [])
        period_advances = advances_by_courier.get(dp_key, [])
        period_cuts = sorted(
            cuts_by_courier.get(dp_key, []),
            key=lambda item: item.created_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )

        cash_collected = Decimal("0.00")
        earnings = Decimal("0.00")
        tips = Decimal("0.00")
        debt_generated = Decimal("0.00")
        for order in period_orders:
            order_earnings = order.delivery_earnings or Decimal("0.00")
            earnings += order_earnings
            tips += order.tip_amount or Decimal("0.00")
            if order.payment_method == "cash":
                collected = (order.total or Decimal("0.00")) + (
                    order.recharge_total or Decimal("0.00")
                )
                cash_collected += collected
                debt_generated += max(collected - order_earnings, Decimal("0.00"))

        shipment_earnings = sum(
            (s.courier_earnings or Decimal("0.00")) for s in period_shipments
        )
        shipment_cash = sum(
            (s.amount_to_collect or Decimal("0.00"))
            for s in period_shipments
            if s.status == "delivered" and (s.amount_to_collect or 0) > 0
        )
        advances_amount = sum((a.amount or Decimal("0.00")) for a in period_advances)
        cuts_net = sum((p.net_amount or Decimal("0.00")) for p in period_cuts)
        cuts_paid = sum(
            (p.net_amount or Decimal("0.00"))
            for p in period_cuts
            if p.status == "paid"
        )
        cuts_pending = sum(
            (p.net_amount or Decimal("0.00"))
            for p in period_cuts
            if p.status == "pending"
        )

        row = {
            "id": dp_key,
            "name": user.name or user.email,
            "email": user.email,
            "phone": user.phone,
            "is_available": bool(dp.is_available),
            "payout_method": dp.payout_method,
            "payout_frequency_days": dp.payout_frequency_days,
            "period": {
                "orders": len(period_orders),
                "cash_collected": _money(cash_collected),
                "earnings": _money(earnings),
                "tips": _money(tips),
                "debt_generated": _money(debt_generated),
                "shipment_earnings": _money(shipment_earnings),
                "shipment_cash": _money(shipment_cash),
                "advances": _money(advances_amount),
                "cuts": len(period_cuts),
                "cuts_net": _money(cuts_net),
                "cuts_paid": _money(cuts_paid),
                "cuts_pending": _money(cuts_pending),
            },
            "current": {
                "credit": _money(balance["credit"]),
                "debt": _money(balance["debt"]),
                "advances": _money(balance["advances"]),
                "net": _money(balance["net"]),
                "last_payout_date": (
                    balance["last_payout"].isoformat()
                    if balance["last_payout"]
                    else None
                ),
                "next_payout_date": next_payout_date(
                    balance["last_payout"], dp.payout_frequency_days
                ).isoformat(),
            },
            "cuts": [_serialize_cut(p) for p in period_cuts],
        }
        rows.append(row)

        totals["orders"] += len(period_orders)
        totals["cash_collected"] += cash_collected
        totals["earnings"] += earnings
        totals["tips"] += tips
        totals["debt_generated"] += debt_generated
        totals["shipment_earnings"] += shipment_earnings
        totals["shipment_cash"] += shipment_cash
        totals["advances"] += advances_amount
        totals["cuts"] += len(period_cuts)
        totals["cuts_net"] += cuts_net
        totals["cuts_paid"] += cuts_paid
        totals["cuts_pending"] += cuts_pending

    return {
        "period": {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
        },
        "totals": {key: _money(value) if isinstance(value, Decimal) else value for key, value in totals.items()},
        "couriers": rows,
    }
