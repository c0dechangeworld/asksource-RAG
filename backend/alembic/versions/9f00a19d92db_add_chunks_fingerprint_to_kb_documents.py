"""add chunks_fingerprint to kb_documents

Revision ID: 9f00a19d92db
Revises: f2af6ea72f21
Create Date: 2026-11-18 20:23:49.794544

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9f00a19d92db'
down_revision: Union[str, Sequence[str], None] = 'f2af6ea72f21'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 只加可空列，不回填：NULL 本身就是安全默认（无产物可复用 → 走全量重建），
    # 存量行不必也不能被伪造成"已切分完成"
    op.add_column(
        'kb_documents',
        sa.Column(
            'chunks_fingerprint', sa.String(length=80), nullable=True,
            comment='切片产物指纹 v{流水线版本}:{file_hash}；一致则复用已落行，不重新解析切分',
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('kb_documents', 'chunks_fingerprint')
