"""add user profile fields and audit columns

Revision ID: 0ee0a3052840
Revises: 6228a86800f9
Create Date: 2026-11-11 09:55:41.201768

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0ee0a3052840'
down_revision: Union[str, Sequence[str], None] = '6228a86800f9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 需要加审计列的表
_TABLES = ("users", "refresh_tokens")


def upgrade() -> None:
    """Upgrade schema."""
    # 1) 时间戳列重命名（保留存量数据），MySQL 原生 CHANGE COLUMN 写法
    for table in _TABLES:
        op.execute(
            f"ALTER TABLE {table} CHANGE COLUMN created_at create_time DATETIME "
            "NOT NULL DEFAULT CURRENT_TIMESTAMP"
        )
        op.execute(
            f"ALTER TABLE {table} CHANGE COLUMN updated_at update_time DATETIME "
            "NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        )

    # 2) users 新增资料字段
    op.add_column('users', sa.Column('phone', sa.String(length=20), nullable=True))
    op.add_column('users', sa.Column('nickname', sa.String(length=64), nullable=True))
    op.add_column('users', sa.Column('last_login_at', sa.DateTime(), nullable=True))

    # 3) 审计字段：先以可空加入，回填后再收紧为 NOT NULL
    for table in _TABLES:
        op.add_column(table, sa.Column('create_user_id', sa.BigInteger(), nullable=True, comment='创建人 ID'))
        op.add_column(table, sa.Column('create_by', sa.String(length=64), nullable=True, comment='创建人名称'))
        op.add_column(table, sa.Column('update_user_id', sa.BigInteger(), nullable=True, comment='更新人 ID'))
        op.add_column(table, sa.Column('update_by', sa.String(length=64), nullable=True, comment='更新人名称'))
        op.add_column(table, sa.Column('del_flag', sa.Integer(), server_default='0', nullable=False, comment='删除标记：0-未删除，1-已删除'))
        op.add_column(table, sa.Column('version', sa.Integer(), server_default='0', nullable=False, comment='乐观锁版本号'))

        # 存量行回填为系统创建
        op.execute(
            f"UPDATE {table} SET create_user_id = 0, create_by = 'system' "
            "WHERE create_user_id IS NULL"
        )
        op.alter_column(table, 'create_user_id', existing_type=sa.BigInteger(), nullable=False)
        op.alter_column(table, 'create_by', existing_type=sa.String(length=64), nullable=False)

    # 4) 手机号唯一索引（放在加列之后，避免空表外的顺序问题）
    op.create_index(op.f('ix_users_phone'), 'users', ['phone'], unique=True)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_users_phone'), table_name='users')

    for table in _TABLES:
        op.drop_column(table, 'version')
        op.drop_column(table, 'del_flag')
        op.drop_column(table, 'update_by')
        op.drop_column(table, 'update_user_id')
        op.drop_column(table, 'create_by')
        op.drop_column(table, 'create_user_id')

    op.drop_column('users', 'last_login_at')
    op.drop_column('users', 'nickname')
    op.drop_column('users', 'phone')

    # 时间戳列改回原名
    for table in _TABLES:
        op.execute(
            f"ALTER TABLE {table} CHANGE COLUMN update_time updated_at DATETIME "
            "NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        )
        op.execute(
            f"ALTER TABLE {table} CHANGE COLUMN create_time created_at DATETIME "
            "NOT NULL DEFAULT CURRENT_TIMESTAMP"
        )
