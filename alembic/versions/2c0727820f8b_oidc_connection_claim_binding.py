"""oidc connection claim binding

Record which claim (provider `bind_claim`) and value an OIDC connection is bound by, so
users can be matched on a stable claim such as `sub` instead of email (issue #10).

Revision ID: 2c0727820f8b
Revises: f2c4b7d18a90
Create Date: 2026-12-16

"""
from typing import Sequence, Union

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '2c0727820f8b'
down_revision: Union[str, None] = 'f2c4b7d18a90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('oidc_connections', sa.Column('bound_claim', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column('oidc_connections', sa.Column('bound_value', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.create_index(
        'ix_oidc_connections_binding', 'oidc_connections', ['provider', 'bound_claim', 'bound_value'], unique=True
    )


def downgrade() -> None:
    op.drop_index('ix_oidc_connections_binding', table_name='oidc_connections')
    op.drop_column('oidc_connections', 'bound_value')
    op.drop_column('oidc_connections', 'bound_claim')
