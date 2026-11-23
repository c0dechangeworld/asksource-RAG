"""add reasoning to messages

Revision ID: 7c3b1e4a8d52
Revises: f1d491b36b1c
Create Date: 2026-11-20 16:05:12.483017

思考型模型的思维链（上游 delta.reasoning_content）此前在解析层被压成空串，只在流上
冒一个"在想"的信号，落到库里后连这点痕迹都没有。现在把它原样交出来并落进 messages，
供前端的可折叠思考区在生成中、刷新后、回看历史时都能展开。

- 可空新列一步到位：NULL 语义天然（user 行、非思考模型、思考型模型一帧没吐），不需要
  "加列 → 回填 → 收紧 NOT NULL"三步。
- 类型跟 content 一样用 MEDIUMTEXT：思维链常比正文长一个量级（实测一问 93 个 reasoning
  帧对 7 个正文帧），TEXT 的 64KB 上限对长推理不宽裕。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision: str = '7c3b1e4a8d52'
down_revision: Union[str, Sequence[str], None] = 'f1d491b36b1c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'messages',
        sa.Column('reasoning', mysql.MEDIUMTEXT(), nullable=True,
                  comment='思维链原文（仅 assistant 行且思考型模型；不进上行的上下文）'),
    )
    # 列序落在表尾而不是模型里 content 之后：物理顺序不影响读写，不为对齐去重排整表。


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('messages', 'reasoning')
