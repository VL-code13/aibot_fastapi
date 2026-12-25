"""add publishing status to post

Revision ID: 876b88c41317
Revises: 3d36ae5b60e0
Create Date: 2026-12-25 16:00:46.496263

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '876b88c41317'
down_revision: Union[str, Sequence[str], None] = '3d36ae5b60e0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TYPE poststatus ADD VALUE IF NOT EXISTS 'PUBLISHING'")


def downgrade() -> None:
    """Downgrade schema."""
    # PostgreSQL не поддерживает удаление отдельного значения из ENUM напрямую.
    pass
