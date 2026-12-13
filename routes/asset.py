"""Personal assets CRUD routes."""

from datetime import date, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session

from database import get_session
from models import User
from services.auth import get_current_user, get_master_key
from dtos.asset import (
    AssetCreate,
    AssetUpdate,
    AssetSell,
    AssetResponse,
    AssetSummaryResponse,
    AssetValuationCreate,
    AssetValuationUpdate,
    AssetValuationResponse,
)
from services.asset import (
    create_asset,
    get_asset,
    get_user_assets,
    update_asset,
    delete_asset as service_delete_asset,
    sell_asset as service_sell_asset,
    cancel_asset_sale,
    create_valuation,
    update_valuation as service_update_valuation,
    get_asset_valuations,
    delete_valuation as service_delete_valuation,
    get_asset_portfolio_history,
    get_asset_rebuild_start_date,
    get_asset_acquired_at,
    SALE_VALUATION_SOURCE,
)
from services.account_history import rebuild_account_history_now
from services.encryption import hash_index
from dtos.transaction import AccountHistorySnapshotResponse

router = APIRouter(prefix="/assets", tags=["Assets"])


def _rebuild_asset_history(
    user_uuid: str,
    master_key: str,
    from_date,
) -> None:
    """Rebuild the history of the user's ASSET virtual account from *from_date*."""
    user_uuid_bidx = hash_index(user_uuid, master_key)
    virtual_account_id = f"ASSET_PORTFOLIO::{user_uuid_bidx}"
    account_id_bidx = hash_index(virtual_account_id, master_key)
    rebuild_account_history_now(
        user_uuid,
        account_id_bidx,
        from_date,
        master_key,
    )


@router.post("", response_model=AssetResponse, status_code=201)
def create(
    data: AssetCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Create a new personal asset."""
    result = create_asset(session, data, current_user.uuid, master_key)

    try:
        if result.acquisition_date:
            from_date = datetime.fromisoformat(result.acquisition_date.replace("Z", "+00:00")).date()
        else:
            from_date = datetime.now(timezone.utc).date()
    except Exception:
        from_date = datetime.now(timezone.utc).date()

    _rebuild_asset_history(current_user.uuid, master_key, from_date)
    return result


@router.get("", response_model=AssetSummaryResponse)
def list_assets(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Get all personal assets with summary for current user."""
    return get_user_assets(session, current_user.uuid, master_key)


@router.get("/history", response_model=list[AccountHistorySnapshotResponse])
def get_portfolio_history(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Get historical daily snapshots for the user's asset portfolio."""
    return get_asset_portfolio_history(session, current_user.uuid, master_key)


@router.get("/journal", response_model=list[AssetResponse])
def journal(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Every asset the user has owned, sold ones included: the journal's purchases and sales."""
    return get_user_assets(session, current_user.uuid, master_key, include_sold=True).assets


@router.get("/{asset_id}", response_model=AssetResponse)
def get_one(
    asset_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Get a specific personal asset."""
    asset = get_asset(session, asset_id, current_user.uuid, master_key)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    return asset


@router.put("/{asset_id}", response_model=AssetResponse)
def update(
    asset_id: str,
    data: AssetUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Update a personal asset."""
    from models.asset import Asset as AssetModel
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    asset_model = session.get(AssetModel, asset_id)

    old_acquired_at = get_asset_acquired_at(asset_model, master_key)

    result = update_asset(session, asset_model, data, master_key)

    rebuild_from: date | None = None

    if data.acquisition_date is not None:
        try:
            new_acquired_at = datetime.fromisoformat(
                data.acquisition_date.replace("Z", "+00:00")
            ).date()
        except Exception:
            new_acquired_at = old_acquired_at
        rebuild_from = min(old_acquired_at, new_acquired_at)

    if data.purchase_price is not None:
        rebuild_from = min(rebuild_from, old_acquired_at) if rebuild_from else old_acquired_at

    if rebuild_from is not None:
        _rebuild_asset_history(current_user.uuid, master_key, rebuild_from)

    return result


@router.delete("/{asset_id}", status_code=204)
def delete(
    asset_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Delete a personal asset and its valuation history."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    from models.asset import Asset as AssetModel
    asset_model = session.get(AssetModel, asset_id)
    acquired_at = get_asset_acquired_at(asset_model, master_key)

    service_delete_asset(session, asset_id)
    _rebuild_asset_history(current_user.uuid, master_key, acquired_at)
    return None


@router.post("/{asset_id}/sell", response_model=AssetResponse)
def sell(
    asset_id: str,
    data: AssetSell,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Mark a personal asset as sold."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    from models.asset import Asset as AssetModel

    asset_model = session.get(AssetModel, asset_id)
    acquired_at = get_asset_acquired_at(asset_model, master_key)

    try:
        sold_at = datetime.fromisoformat(data.sold_at.replace("Z", "+00:00")).date()
    except Exception:
        sold_at = datetime.now(timezone.utc).date()

    result = service_sell_asset(session, asset_id, data, master_key)

    rebuild_from = min(acquired_at, sold_at)
    _rebuild_asset_history(current_user.uuid, master_key, rebuild_from)

    return result


@router.post("/{asset_id}/cancel-sale", response_model=AssetResponse)
def cancel_sale(
    asset_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Undo a sale entered by mistake: the asset counts again from its sale date on."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")
    if existing.sold_at is None:
        raise HTTPException(status_code=400, detail="Ce bien n'est pas vendu")

    from models.asset import Asset as AssetModel

    acquired_at = get_asset_acquired_at(session.get(AssetModel, asset_id), master_key)
    try:
        sold_at = datetime.fromisoformat(existing.sold_at.replace("Z", "+00:00")).date()
    except Exception:
        sold_at = acquired_at

    result = cancel_asset_sale(session, asset_id, master_key)
    _rebuild_asset_history(current_user.uuid, master_key, min(acquired_at, sold_at))
    return result


@router.get("/{asset_id}/valuations", response_model=list[AssetValuationResponse])
def list_valuations(
    asset_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Get valuation history for an asset."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    return get_asset_valuations(session, asset_id, master_key)


@router.post("/{asset_id}/valuations", response_model=AssetValuationResponse, status_code=201)
def add_valuation(
    asset_id: str,
    data: AssetValuationCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Add a new valuation entry for an asset."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Determine rebuild start BEFORE creating the new valuation (so the new
    # entry is not yet in the DB when we search for the previous one)
    try:
        val_date = datetime.fromisoformat(data.valued_at.replace("Z", "+00:00")).date()
    except Exception:
        val_date = datetime.now(timezone.utc).date()

    from_date = get_asset_rebuild_start_date(session, asset_id, val_date, master_key)

    try:
        result = create_valuation(session, asset_id, data, master_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _rebuild_asset_history(current_user.uuid, master_key, from_date)

    return result


@router.put("/{asset_id}/valuations/{valuation_id}", response_model=AssetValuationResponse)
def edit_valuation(
    asset_id: str,
    valuation_id: str,
    data: AssetValuationUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Update a valuation entry."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    from models.asset import AssetValuation as AssetValuationModel

    valuation = session.get(AssetValuationModel, valuation_id)
    if not valuation or valuation.asset_uuid != asset_id:
        raise HTTPException(status_code=404, detail="Valuation not found")

    try:
        from services.encryption import decrypt_data
        old_raw = decrypt_data(valuation.valued_at_enc, master_key)
    except Exception:
        old_raw = valuation.valued_at_enc

    try:
        old_date = datetime.fromisoformat(old_raw.replace("Z", "+00:00")).date()
    except Exception:
        old_date = datetime.now(timezone.utc).date()

    old_from = get_asset_rebuild_start_date(session, asset_id, old_date, master_key)

    try:
        result = service_update_valuation(session, valuation, data, master_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        new_date = datetime.fromisoformat(result.valued_at.replace("Z", "+00:00")).date()
    except Exception:
        new_date = old_date

    new_from = get_asset_rebuild_start_date(session, asset_id, new_date, master_key)
    rebuild_from = min(old_from, new_from)

    _rebuild_asset_history(current_user.uuid, master_key, rebuild_from)

    return result


@router.delete("/{asset_id}/valuations/{valuation_id}", status_code=204)
def remove_valuation(
    asset_id: str,
    valuation_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """Delete a valuation entry."""
    existing = get_asset(session, asset_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Capture the valuation date BEFORE deleting it so we can find the right from_date
    from models.asset import AssetValuation as AssetValuationModel
    v = session.get(AssetValuationModel, valuation_id)
    if not v or v.asset_uuid != asset_id:
        raise HTTPException(status_code=404, detail="Valuation not found")
    if v.source == SALE_VALUATION_SOURCE:
        raise HTTPException(status_code=400, detail="L'estimation de la vente part avec la vente : annulez la vente.")

    try:
        from services.encryption import decrypt_data
        val_date_raw = decrypt_data(v.valued_at_enc, master_key)
    except Exception:
        val_date_raw = v.valued_at_enc

    try:
        val_date = datetime.fromisoformat(val_date_raw.replace("Z", "+00:00")).date()
    except Exception:
        val_date = datetime.now(timezone.utc).date()

    from_date = get_asset_rebuild_start_date(session, asset_id, val_date, master_key)

    if not service_delete_valuation(session, valuation_id):
        raise HTTPException(status_code=404, detail="Valuation not found")

    _rebuild_asset_history(current_user.uuid, master_key, from_date)

    return None
