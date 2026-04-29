from __future__ import annotations

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from app.api.deps import AdminDep, SessionDep
from app.models.connection import (
    ProxmoxConnection,
    ProxmoxPureLink,
    PureConnection,
    SshCredential,
)
from app.schemas.connection import (
    ProxmoxConnectionIn,
    ProxmoxConnectionOut,
    ProxmoxConnectionUpdate,
    PureArrayLink,
    PureConnectionIn,
    PureConnectionOut,
    PureConnectionUpdate,
    SshCredentialIn,
    SshCredentialOut,
    SshCredentialUpdate,
    TestResult,
)
from app.services.crypto import encrypt
from app.services.proxmox import ProxmoxService
from app.services.pure import PureService
from app.services.ssh import SshService

router = APIRouter(prefix="/connections", tags=["connections"])


# --- Proxmox ---------------------------------------------------------------

def _proxmox_out(row: ProxmoxConnection) -> ProxmoxConnectionOut:
    return ProxmoxConnectionOut(
        id=row.id,
        name=row.name,
        host=row.host,
        port=row.port,
        verify_ssl=row.verify_ssl,
        auth_mode=row.auth_mode,
        username=row.username,
        token_name=row.token_name,
        ssh_credential_id=row.ssh_credential_id,
        pure_arrays=[
            PureArrayLink(
                pure_connection_id=lnk.pure_connection_id,
                pure_host_group=lnk.pure_host_group,
            )
            for lnk in row.pure_links
        ],
        node_ssh_suffix=row.node_ssh_suffix,
        created_at=row.created_at,
    )


async def _validate_pure_ids(session, links: list[PureArrayLink]) -> None:
    if not links:
        return
    seen: set[int] = set()
    for lnk in links:
        if lnk.pure_connection_id in seen:
            raise HTTPException(
                400,
                f"pure_connection_id {lnk.pure_connection_id} listed more than once",
            )
        seen.add(lnk.pure_connection_id)
        if not await session.get(PureConnection, lnk.pure_connection_id):
            raise HTTPException(
                400, f"pure_connection_id {lnk.pure_connection_id} not found"
            )


@router.get("/proxmox", response_model=list[ProxmoxConnectionOut])
async def list_proxmox(session: SessionDep, _: AdminDep) -> list[ProxmoxConnectionOut]:
    rows = (await session.execute(select(ProxmoxConnection))).scalars().all()
    return [_proxmox_out(r) for r in rows]


@router.post("/proxmox", response_model=ProxmoxConnectionOut, status_code=201)
async def create_proxmox(
    payload: ProxmoxConnectionIn, session: SessionDep, _: AdminDep
) -> ProxmoxConnectionOut:
    await _validate_pure_ids(session, payload.pure_arrays)
    row = ProxmoxConnection(
        name=payload.name,
        host=payload.host,
        port=payload.port,
        verify_ssl=payload.verify_ssl,
        auth_mode=payload.auth_mode,
        username=payload.username,
        token_name=payload.token_name,
        secret_enc=encrypt(payload.secret),
        ssh_credential_id=payload.ssh_credential_id,
        node_ssh_suffix=payload.node_ssh_suffix,
    )
    row.pure_links = [
        ProxmoxPureLink(
            pure_connection_id=lnk.pure_connection_id,
            pure_host_group=lnk.pure_host_group,
        )
        for lnk in payload.pure_arrays
    ]
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _proxmox_out(row)


@router.patch("/proxmox/{conn_id}", response_model=ProxmoxConnectionOut)
async def update_proxmox(
    conn_id: int, payload: ProxmoxConnectionUpdate, session: SessionDep, _: AdminDep
) -> ProxmoxConnectionOut:
    row = await session.get(ProxmoxConnection, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    data = payload.model_dump(exclude_unset=True)
    if "secret" in data:
        row.secret_enc = encrypt(data.pop("secret"))
    new_links = data.pop("pure_arrays", None)
    if new_links is not None:
        await _validate_pure_ids(session, payload.pure_arrays or [])
        row.pure_links = [
            ProxmoxPureLink(
                pure_connection_id=lnk.pure_connection_id,
                pure_host_group=lnk.pure_host_group,
            )
            for lnk in (payload.pure_arrays or [])
        ]
    for k, v in data.items():
        setattr(row, k, v)
    await session.commit()
    await session.refresh(row)
    return _proxmox_out(row)


@router.delete("/proxmox/{conn_id}", status_code=204)
async def delete_proxmox(conn_id: int, session: SessionDep, _: AdminDep) -> None:
    row = await session.get(ProxmoxConnection, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    await session.delete(row)
    await session.commit()


@router.post("/proxmox/{conn_id}/test", response_model=TestResult)
async def test_proxmox(conn_id: int, session: SessionDep, _: AdminDep) -> TestResult:
    row = await session.get(ProxmoxConnection, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    try:
        svc = ProxmoxService.from_model(row)
        version = await svc.get_version()
        return TestResult(ok=True, detail=f"Connected. Proxmox version: {version}")
    except Exception as e:
        return TestResult(ok=False, detail=str(e))


# --- Pure ------------------------------------------------------------------

@router.get("/pure", response_model=list[PureConnectionOut])
async def list_pure(session: SessionDep, _: AdminDep) -> list[PureConnectionOut]:
    rows = (await session.execute(select(PureConnection))).scalars().all()
    return [PureConnectionOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/pure", response_model=PureConnectionOut, status_code=201)
async def create_pure(
    payload: PureConnectionIn, session: SessionDep, _: AdminDep
) -> PureConnectionOut:
    row = PureConnection(
        name=payload.name,
        host=payload.host,
        verify_ssl=payload.verify_ssl,
        api_token_enc=encrypt(payload.api_token),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return PureConnectionOut.model_validate(row, from_attributes=True)


@router.patch("/pure/{conn_id}", response_model=PureConnectionOut)
async def update_pure(
    conn_id: int, payload: PureConnectionUpdate, session: SessionDep, _: AdminDep
) -> PureConnectionOut:
    row = await session.get(PureConnection, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    data = payload.model_dump(exclude_unset=True)
    if "api_token" in data:
        row.api_token_enc = encrypt(data.pop("api_token"))
    for k, v in data.items():
        setattr(row, k, v)
    await session.commit()
    await session.refresh(row)
    return PureConnectionOut.model_validate(row, from_attributes=True)


@router.delete("/pure/{conn_id}", status_code=204)
async def delete_pure(conn_id: int, session: SessionDep, _: AdminDep) -> None:
    row = await session.get(PureConnection, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    await session.delete(row)
    await session.commit()


@router.post("/pure/{conn_id}/test", response_model=TestResult)
async def test_pure(conn_id: int, session: SessionDep, _: AdminDep) -> TestResult:
    row = await session.get(PureConnection, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    try:
        svc = PureService.from_model(row)
        info = await svc.get_array_info()
        return TestResult(ok=True, detail=f"Connected to array {info}")
    except Exception as e:
        return TestResult(ok=False, detail=str(e))


# --- SSH -------------------------------------------------------------------

def _ssh_out(row: SshCredential) -> SshCredentialOut:
    return SshCredentialOut(
        id=row.id,
        name=row.name,
        username=row.username,
        has_private_key=bool(row.private_key_enc),
        has_password=bool(row.password_enc),
        strict_host_key=row.strict_host_key,
        created_at=row.created_at,
    )


@router.get("/ssh", response_model=list[SshCredentialOut])
async def list_ssh(session: SessionDep, _: AdminDep) -> list[SshCredentialOut]:
    rows = (await session.execute(select(SshCredential))).scalars().all()
    return [_ssh_out(r) for r in rows]


@router.post("/ssh", response_model=SshCredentialOut, status_code=201)
async def create_ssh(
    payload: SshCredentialIn, session: SessionDep, _: AdminDep
) -> SshCredentialOut:
    row = SshCredential(
        name=payload.name,
        username=payload.username,
        private_key_enc=encrypt(payload.private_key) if payload.private_key else None,
        passphrase_enc=encrypt(payload.passphrase) if payload.passphrase else None,
        password_enc=encrypt(payload.password) if payload.password else None,
        known_hosts=payload.known_hosts,
        strict_host_key=payload.strict_host_key,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _ssh_out(row)


@router.patch("/ssh/{conn_id}", response_model=SshCredentialOut)
async def update_ssh(
    conn_id: int, payload: SshCredentialUpdate, session: SessionDep, _: AdminDep
) -> SshCredentialOut:
    row = await session.get(SshCredential, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    data = payload.model_dump(exclude_unset=True)
    for field in ("private_key", "passphrase", "password"):
        if field in data:
            val = data.pop(field)
            setattr(row, f"{field}_enc", encrypt(val) if val else None)
    for k, v in data.items():
        setattr(row, k, v)
    await session.commit()
    await session.refresh(row)
    return _ssh_out(row)


@router.delete("/ssh/{conn_id}", status_code=204)
async def delete_ssh(conn_id: int, session: SessionDep, _: AdminDep) -> None:
    row = await session.get(SshCredential, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    await session.delete(row)
    await session.commit()


@router.post("/ssh/{conn_id}/test", response_model=TestResult)
async def test_ssh(
    conn_id: int, host: str, session: SessionDep, _: AdminDep
) -> TestResult:
    row = await session.get(SshCredential, conn_id)
    if not row:
        raise HTTPException(404, "not found")
    try:
        svc = SshService.from_model(row)
        out = await svc.run(host, "uname -a && which lvm && which lvs")
        return TestResult(ok=out.exit_status == 0, detail=out.stdout.strip() or out.stderr.strip())
    except Exception as e:
        return TestResult(ok=False, detail=str(e))
