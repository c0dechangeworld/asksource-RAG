"""add system_settings table

Revision ID: 3d8f2c6a91b4
Revises: c9e4a1b73f52
Create Date: 2026-11-18 10:21:36.482913

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = '3d8f2c6a91b4'
down_revision: Union[str, None] = 'c9e4a1b73f52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'system_settings',
        sa.Column('setting_key', sa.String(length=64), nullable=False, comment='配置键，如 embedding_api_key:siliconflow'),
        sa.Column('value_encrypted', mysql.MEDIUMTEXT(), nullable=False, comment='配置值（Fernet 密文）'),
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('create_time', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.Column('update_time', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.Column('create_user_id', sa.BigInteger(), nullable=False, comment='创建人 ID'),
        sa.Column('create_by', sa.String(length=64), nullable=False, comment='创建人名称'),
        sa.Column('update_user_id', sa.BigInteger(), nullable=True, comment='更新人 ID'),
        sa.Column('update_by', sa.String(length=64), nullable=True, comment='更新人名称'),
        sa.Column('del_flag', sa.Integer(), server_default='0', nullable=False, comment='删除标记：0-未删除，1-已删除'),
        sa.Column('version', sa.Integer(), server_default='0', nullable=False, comment='乐观锁版本号'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('setting_key'),
    )


def downgrade() -> None:
    op.drop_table('system_settings')
