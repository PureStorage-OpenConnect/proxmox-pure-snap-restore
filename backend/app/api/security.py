from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.api.deps import AdminDep
from app.services import tls as tls_svc

router = APIRouter(prefix="/security", tags=["security"])


class RegenerateIn(BaseModel):
    common_name: str = Field(default="proxmox-pure-snap-restore")
    days: int = Field(default=825, ge=1, le=3650)
    reload: bool = Field(default=True)


class ReloadResult(BaseModel):
    ok: bool
    detail: str | None = None


@router.get("/tls")
async def get_tls(_: AdminDep) -> dict:
    return asdict(tls_svc.read_status())


@router.post("/tls/upload")
async def upload_tls(
    _: AdminDep,
    cert: UploadFile = File(...),
    key: UploadFile = File(...),
    reload: bool = Form(default=True),
) -> dict:
    cert_pem = await cert.read()
    key_pem = await key.read()
    if not cert_pem or not key_pem:
        raise HTTPException(400, "cert and key files are required and must not be empty")
    try:
        tls_svc.write_cert_and_key(cert_pem, key_pem)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    reload_detail: str | None = None
    if reload:
        try:
            tls_svc.reload_frontend()
        except Exception as e:
            reload_detail = f"cert saved but reload failed: {e}"
    out = asdict(tls_svc.read_status())
    if reload_detail:
        out["reload_error"] = reload_detail
    return out


@router.post("/tls/regenerate")
async def regenerate_tls(payload: RegenerateIn, _: AdminDep) -> dict:
    cert_pem, key_pem = tls_svc.generate_self_signed(
        common_name=payload.common_name, days=payload.days,
    )
    tls_svc.write_cert_and_key(cert_pem, key_pem)
    reload_detail: str | None = None
    if payload.reload:
        try:
            tls_svc.reload_frontend()
        except Exception as e:
            reload_detail = f"cert saved but reload failed: {e}"
    out = asdict(tls_svc.read_status())
    if reload_detail:
        out["reload_error"] = reload_detail
    return out


@router.post("/tls/reload", response_model=ReloadResult)
async def reload_tls(_: AdminDep) -> ReloadResult:
    try:
        tls_svc.reload_frontend()
        return ReloadResult(ok=True, detail="nginx reload signal sent")
    except Exception as e:
        return ReloadResult(ok=False, detail=str(e))
