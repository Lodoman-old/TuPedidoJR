from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.user import User
from app.services.delivery_monitor_service import delivery_monitor

router = APIRouter()


@router.get("/delivery/monitor")
async def get_delivery_monitor(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    return await delivery_monitor(db)
