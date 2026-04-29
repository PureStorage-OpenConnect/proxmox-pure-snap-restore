from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class PureArrayLink(BaseModel):
    """One Proxmox<->Pure association with its per-array host group."""
    pure_connection_id: int
    pure_host_group: Optional[str] = None


class ProxmoxConnectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host: str
    port: int = 8006
    verify_ssl: bool = False
    auth_mode: Literal["token", "password"] = "token"
    username: str  # e.g. "root@pam" or "apiuser@pve"
    token_name: Optional[str] = None
    # Secret: token value or password (write-only)
    secret: str
    ssh_credential_id: Optional[int] = None
    pure_arrays: list[PureArrayLink] = Field(default_factory=list)
    node_ssh_suffix: Optional[str] = None


class ProxmoxConnectionUpdate(BaseModel):
    name: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    verify_ssl: Optional[bool] = None
    auth_mode: Optional[Literal["token", "password"]] = None
    username: Optional[str] = None
    token_name: Optional[str] = None
    secret: Optional[str] = None
    ssh_credential_id: Optional[int] = None
    # When provided, replaces the full set of linked Pure arrays. Omit to
    # leave the existing links untouched.
    pure_arrays: Optional[list[PureArrayLink]] = None
    node_ssh_suffix: Optional[str] = None


class ProxmoxConnectionOut(BaseModel):
    id: int
    name: str
    host: str
    port: int
    verify_ssl: bool
    auth_mode: str
    username: str
    token_name: Optional[str]
    ssh_credential_id: Optional[int]
    pure_arrays: list[PureArrayLink] = Field(default_factory=list)
    node_ssh_suffix: Optional[str]
    created_at: datetime


class PureConnectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host: str
    verify_ssl: bool = False
    api_token: str


class PureConnectionUpdate(BaseModel):
    name: Optional[str] = None
    host: Optional[str] = None
    verify_ssl: Optional[bool] = None
    api_token: Optional[str] = None


class PureConnectionOut(BaseModel):
    id: int
    name: str
    host: str
    verify_ssl: bool
    created_at: datetime


class SshCredentialIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    username: str = "root"
    private_key: Optional[str] = None
    passphrase: Optional[str] = None
    password: Optional[str] = None
    known_hosts: Optional[str] = None
    strict_host_key: bool = False


class SshCredentialUpdate(BaseModel):
    name: Optional[str] = None
    username: Optional[str] = None
    private_key: Optional[str] = None
    passphrase: Optional[str] = None
    password: Optional[str] = None
    known_hosts: Optional[str] = None
    strict_host_key: Optional[bool] = None


class SshCredentialOut(BaseModel):
    id: int
    name: str
    username: str
    has_private_key: bool
    has_password: bool
    strict_host_key: bool
    created_at: datetime


class TestResult(BaseModel):
    ok: bool
    detail: str = ""
