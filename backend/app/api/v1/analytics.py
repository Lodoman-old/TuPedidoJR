"""Registro de visitas, eventos y analítica de negocio."""
import csv
import io
import logging
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_optional_user
from app.db.session import get_db
from app.models.analytics_event import AnalyticsEvent
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.access_log_service import record_access, role_for
from app.services.analytics_service import (
    EVENT_TYPES,
    analytics_summary,
)
from app.services.retention_service import retention_report
from app.services.schedule_service import local_today
from app.services.security_service import client_ip

logger = logging.getLogger(__name__)
router = APIRouter()


class VisitIn(BaseModel):
    path: str | None = Field(default=None, max_length=300)


class PublicVisitIn(BaseModel):
    path: str | None = Field(default=None, max_length=300)
    visitor_id: str | None = Field(default=None, max_length=64)


PUBLIC_VISIT_EVENTS = {
    "/": "landing_view",
    "/web/inicio": "landing_view",
    "/web/login": "login_view",
}


class AnalyticsEventIn(BaseModel):
    event_type: Literal["business_view", "add_to_cart", "checkout_start", "item_view"]
    restaurant_id: str | None = None
    path: str | None = Field(default=None, max_length=300)
    visitor_id: str | None = Field(default=None, max_length=64)
    data: dict = Field(default_factory=dict)


@router.post("/visit", status_code=204)
async def register_visit(
    body: VisitIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cuenta la visita y guarda IP, usuario y pantalla.

    Las métricas de audiencia siguen contando solo a clientes; el registro de
    accesos incluye también a administradores, repartidores y negocios.
    """
    try:
        role = await role_for(db, current_user)
        await record_access(
            db,
            current_user,
            role=role,
            ip=client_ip(request),
            path=body.path,
            user_agent=request.headers.get("user-agent"),
        )
        if not current_user.is_superuser:
            today = await local_today(db)
            await db.execute(
                text(
                    """
                    INSERT INTO daily_visits (id, visited_on, user_id, role, views, created_at, updated_at)
                    VALUES (gen_random_uuid(), :day, :user_id, :role, 1, now(), now())
                    ON CONFLICT ON CONSTRAINT uq_daily_visits_user_day
                    DO UPDATE SET views = daily_visits.views + 1,
                                  updated_at = now()
                    """
                ),
                {"day": today, "user_id": current_user.id, "role": role},
            )
            await db.commit()
    except Exception:
        logger.exception("No se pudo registrar la visita")
    return Response(status_code=204)


@router.post("/public-visit", status_code=204)
async def register_public_visit(
    body: PublicVisitIn,
    db: AsyncSession = Depends(get_db),
):
    """Cuenta una visita anónima a la landing o al login."""
    clean_path = (body.path or "/").split("?", 1)[0].strip()[:300] or "/"
    event_type = PUBLIC_VISIT_EVENTS.get(clean_path)
    if not event_type:
        return Response(status_code=204)
    try:
        db.add(
            AnalyticsEvent(
                event_type=event_type,
                path=clean_path,
                visitor_id=(body.visitor_id or "").strip()[:64] or None,
                event_data={},
            )
        )
        await db.commit()
    except Exception:
        logger.exception("No se pudo registrar la visita pública")
        try:
            await db.rollback()
        except Exception:
            pass
    return Response(status_code=204)


@router.post("/event", status_code=204)
async def register_event(
    body: AnalyticsEventIn,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    """Registra un evento del embudo sin interrumpir la navegación."""
    if body.event_type not in EVENT_TYPES:
        raise HTTPException(status_code=400, detail="Evento no válido")
    if not body.restaurant_id:
        return Response(status_code=204)
    restaurant = await db.get(Restaurant, body.restaurant_id)
    if not restaurant:
        return Response(status_code=204)

    data = body.data or {}
    safe_data = {}
    for key, value in data.items():
        if key not in {"menu_item_id", "name", "quantity", "value", "source"}:
            continue
        if not isinstance(value, (str, int, float, bool)):
            continue
        if isinstance(value, str):
            value = value[:200]
        safe_data[key] = value
    event = AnalyticsEvent(
        restaurant_id=restaurant.id,
        user_id=current_user.id if current_user else None,
        visitor_id=(body.visitor_id or "").strip()[:64] or None,
        event_type=body.event_type,
        path=(body.path or "")[:300] or None,
        event_data=safe_data,
    )
    db.add(event)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("No se pudo registrar el evento de analítica")
    return Response(status_code=204)


@router.get("/summary")
async def get_analytics_summary(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    restaurant_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await analytics_summary(
        db,
        current_user,
        date_from=date_from,
        date_to=date_to,
        restaurant_id=restaurant_id,
    )


@router.get("/retention")
async def get_retention_report(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    restaurant_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await retention_report(
        db,
        current_user,
        date_from=date_from,
        date_to=date_to,
        restaurant_id=restaurant_id,
    )


def _csv_response(rows: list[list], header: list[str], filename: str) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export.csv")
async def export_analytics_csv(
    report: str = Query(default="daily"),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    restaurant_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    data = await analytics_summary(
        db,
        current_user,
        date_from=date_from,
        date_to=date_to,
        restaurant_id=restaurant_id,
    )
    period = data["period"]
    if report == "products":
        rows = [
            [row["name"], row["quantity"], row["orders"], row["revenue"]]
            for row in data["top_products"]
        ]
        return _csv_response(
            rows,
            ["Producto", "Cantidad", "Pedidos", "Ventas"],
            f"analitica_productos_{period['date_from']}_{period['date_to']}.csv",
        )
    if report == "services":
        rows = [
            [row["name"], row["bookings"], row["revenue"]]
            for row in data["top_services"]
        ]
        return _csv_response(
            rows,
            ["Servicio", "Citas", "Ventas"],
            f"analitica_servicios_{period['date_from']}_{period['date_to']}.csv",
        )
    if report == "rentals":
        rows = [
            [row["name"], row["quantity"], row["bookings"], row["revenue"]]
            for row in data["top_rentals"]
        ]
        return _csv_response(
            rows,
            ["Artículo", "Cantidad", "Reservas", "Ventas"],
            f"analitica_rentas_{period['date_from']}_{period['date_to']}.csv",
        )
    if report == "lodging":
        rows = [
            [row["name"], row["bookings"], row.get("nights", 0), row["revenue"]]
            for row in data["top_lodging"]
        ]
        return _csv_response(
            rows,
            ["Unidad", "Estancias", "Noches", "Ventas"],
            f"analitica_alojamiento_{period['date_from']}_{period['date_to']}.csv",
        )
    if report == "customers":
        rows = [
            [row["name"], row["orders"], row["revenue"]]
            for row in data["top_customers"]
        ]
        return _csv_response(
            rows,
            ["Cliente", "Operaciones", "Ventas"],
            f"analitica_clientes_{period['date_from']}_{period['date_to']}.csv",
        )
    if report == "businesses":
        rows = [
            [
                row["name"],
                row["business_type"],
                row["visits"],
                row["cart_adds"],
                row["orders"],
                row["appointments"],
                row["rentals"],
                row["lodging"],
                row["transactions"],
                row["revenue"],
            ]
            for row in data["businesses"]
        ]
        return _csv_response(
            rows,
            [
                "Negocio",
                "Tipo",
                "Visitas",
                "Carrito",
                "Pedidos",
                "Citas",
                "Rentas",
                "Alojamiento",
                "Operaciones",
                "Ventas",
            ],
            f"analitica_negocios_{period['date_from']}_{period['date_to']}.csv",
        )
    if report != "daily":
        raise HTTPException(status_code=400, detail="Reporte no válido")
    rows = [
        [
            row["date"],
            row["visits"],
            row["unique_visitors"],
            row["cart_adds"],
            row["checkouts"],
            row["orders"],
            row["appointments"],
            row["rentals"],
            row["lodging"],
            row["transactions"],
            row["sales"],
        ]
        for row in data["by_day"]
    ]
    return _csv_response(
        rows,
        [
            "Fecha",
            "Visitas",
            "Visitantes únicos",
            "Agregados al carrito",
            "Checkouts",
            "Pedidos",
            "Citas",
            "Rentas",
            "Alojamiento",
            "Operaciones",
            "Ventas",
        ],
        f"analitica_diaria_{period['date_from']}_{period['date_to']}.csv",
    )
