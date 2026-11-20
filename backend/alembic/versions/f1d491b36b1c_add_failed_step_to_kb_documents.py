"""add failed_step to kb_documents

Revision ID: f1d491b36b1c
Revises: b4d7e2f1a9c3
Create Date: 2026-11-20 14:41:51.940890

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f1d491b36b1c'
down_revision: Union[str, Sequence[str], None] = 'b4d7e2f1a9c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 可空新列一步到位：NULL = 失败阶段未记录，正是历史行该有的语义，不需要回填收紧三步。
    # 列序落在表尾而非模型里 error_message 之前：物理顺序不影响读写，不为对齐去重排整表。
    op.add_column(
        'kb_documents',
        sa.Column('failed_step', sa.String(length=16), nullable=True,
                  comment='失败阶段：parsing/chunking/embedding（仅 status=failed 时有意义；NULL=未记录）'),
    )
    # 注：autogenerate 另外报了几处纯注释漂移（kb_documents.status/chunk_count、
    # knowledge_bases.embedding_model、system_settings.setting_key）——那是历次改注释
    # 留下的、与本任务无关的 drift，且 MySQL 上注释变更要走一次 ALTER 表元数据。
    # 刻意不夹带；要清就单开一条迁移。


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('kb_documents', 'failed_step')
