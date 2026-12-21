"""API de pedidos multinegocio: pedido padre con subpedidos por negocio."""
from uuid import UUID

from fastapi import APIRouter, Depends, File, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.multi_order import MultiOrderCreateIn, MultiOrderPreviewIn
from app.schemas.order import TransferValidationRequest
from app.services import multi_order_payment_service, multi_order_service

router = APIRouter()


@router.post("/preview")
async def preview_multi_order(
    body: MultiOrderPreviewIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_service.preview_multi_order(db, current_user, body)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_multi_order(
    body: MultiOrderCreateIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_service.create_multi_order(db, current_user, body)


@router.get("")
async def list_multi_orders(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_service.list_multi_orders(db, current_user)


@router.get("/{group_id}")
async def get_multi_order(
    group_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_service.get_multi_order(db, current_user, group_id)


@router.post("/{group_id}/switch-to-cash")
async def switch_multi_order_to_cash(
    group_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_service.switch_group_to_cash(db, current_user, group_id)


@router.post("/{group_id}/validate-transfer")
async def validate_multi_order_transfer(
    group_id: UUID,
    body: TransferValidationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_payment_service.validate_group_transfer(
        db, current_user, group_id, body
    )


@router.post("/{group_id}/validate-transfer-receipt")
async def validate_multi_order_transfer_receipt(
    group_id: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await multi_order_payment_service.validate_group_transfer_receipt(
        db, current_user, group_id, file
    )
