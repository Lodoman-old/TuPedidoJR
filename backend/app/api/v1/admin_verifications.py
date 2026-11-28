"""Panel de códigos de WhatsApp enviados manualmente."""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.user import User
from app.services.phone_verification_service import (
    mark_manual_sent,
    pending_manual,
)

router = APIRouter()


@router.get("/phone-verifications")
async def list_phone_verifications(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    rows = await pending_manual(db)
    result = []
    for record, user in rows:
        result.append(
            {
                "id": str(record.id),
                "user_id": str(user.id),
                "user_name": user.name,
                "phone": record.phone,
                "code": record.code_plain,
                "status": record.status,
                "purpose": record.purpose,
                "created_at": record.created_at.isoformat()
                if record.created_at
                else None,
                "expires_at": record.expires_at.isoformat()
                if record.expires_at
                else None,
                "sent_at": record.sent_at.isoformat()
                if record.sent_at
                else None,
            }
        )
    return result


@router.post("/phone-verifications/{verification_id}/sent")
async def mark_sent(
    verification_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        identifier = uuid.UUID(verification_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Código inválido") from exc
    row = await mark_manual_sent(db, identifier)
    if row is None:
        raise HTTPException(status_code=404, detail="Código no encontrado")
    return {"ok": True, "status": row.status}
