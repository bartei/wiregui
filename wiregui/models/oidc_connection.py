from datetime import datetime

from wiregui.utils.time import utcnow
from uuid import UUID, uuid4

from sqlalchemy import Index
from sqlmodel import Field, JSON, Column, Relationship, SQLModel


class OIDCConnection(SQLModel, table=True):
    __tablename__ = "oidc_connections"
    __table_args__ = (
        # One IdP identity maps to at most one user. NULLs (connections made before
        # binding was recorded) don't collide in PostgreSQL.
        Index("ix_oidc_connections_binding", "provider", "bound_claim", "bound_value", unique=True),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    provider: str
    # The claim the provider binds users by (its `bind_claim`, e.g. "email" or "sub") and
    # that claim's value for this user, as recorded at the last login.
    bound_claim: str | None = None
    bound_value: str | None = None
    refresh_token: str | None = None  # encrypted at application level
    refresh_response: dict | None = Field(default=None, sa_column=Column(JSON))
    refreshed_at: datetime | None = None

    user_id: UUID = Field(foreign_key="users.id", index=True, ondelete="CASCADE")

    inserted_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    # Relationships
    user: "User" = Relationship(back_populates="oidc_connections")


from wiregui.models.user import User  # noqa: E402, F401
