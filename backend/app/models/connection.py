from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class ProxmoxConnection(Base):
    __tablename__ = "proxmox_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=8006)
    verify_ssl: Mapped[bool] = mapped_column(Boolean, default=False)

    # auth_mode: "token" or "password"
    auth_mode: Mapped[str] = mapped_column(String(16), default="token")
    username: Mapped[str] = mapped_column(String(128))  # e.g. "root@pam" or "apiuser@pve"
    token_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Encrypted: token secret or password
    secret_enc: Mapped[str] = mapped_column(Text)

    # Associations needed for the restore flow
    ssh_credential_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Legacy single-array fields. Kept on the row for backwards compatibility
    # with older databases; the authoritative association is the
    # ``proxmox_pure_links`` table (one row per linked Pure array). On first
    # boot the migration in init_db() seeds the link table from these values.
    pure_connection_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pure_host_group: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Suffix appended to short node names returned by the Proxmox API when
    # opening SSH connections (e.g. ".example.com"). Skipped if the node
    # name already contains a dot.
    node_ssh_suffix: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    pure_links: Mapped[list["ProxmoxPureLink"]] = relationship(
        back_populates="proxmox",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class PureConnection(Base):
    __tablename__ = "pure_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    host: Mapped[str] = mapped_column(String(255))  # array mgmt IP/FQDN
    verify_ssl: Mapped[bool] = mapped_column(Boolean, default=False)

    # api_token is preferred; username/password not used for FlashArray REST typically.
    api_token_enc: Mapped[str] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProxmoxPureLink(Base):
    """Many-to-many link between a Proxmox cluster and a Pure FlashArray.

    Each link carries a per-array ``pure_host_group`` because the same
    Proxmox cluster typically has a distinct host group on every array.
    """
    __tablename__ = "proxmox_pure_links"

    proxmox_connection_id: Mapped[int] = mapped_column(
        ForeignKey("proxmox_connections.id", ondelete="CASCADE"), primary_key=True
    )
    pure_connection_id: Mapped[int] = mapped_column(
        ForeignKey("pure_connections.id", ondelete="CASCADE"), primary_key=True
    )
    pure_host_group: Mapped[str | None] = mapped_column(String(128), nullable=True)

    proxmox: Mapped["ProxmoxConnection"] = relationship(back_populates="pure_links")


class SshCredential(Base):
    __tablename__ = "ssh_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    username: Mapped[str] = mapped_column(String(64), default="root")
    # One of the below must be set; private_key preferred.
    private_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    passphrase_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    password_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    known_hosts: Mapped[str | None] = mapped_column(Text, nullable=True)
    strict_host_key: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
