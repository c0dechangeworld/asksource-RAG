"""add elapsed_ms to messages

Revision ID: 2e9a4c7b1f85
Revises: 7c3b1e4a8d52
Create Date: 2026-11-20 16:35:04.118273

问答要给用户一个"这轮花了多久"的数。口径按定稿取**整轮**（请求进路由 → 收尾），
它包含检索、装配与重试退避——用户体感的慢是这些加起来，单报模型那一跳会低估。

- 落一个 INT 毫秒数而不是起止两个 DATETIME：列只回答"多久"，两个时间点反而要面对
  应用时钟与 MySQL NOW() 的对齐问题（本表 create_time 的时区坑就是这么来的）。
- 可空新列一步到位：NULL = 这个列上线前的历史行没记过，与记到 0ms 是两回事
  （0 会被读成"瞬间答完"）。
- INT 上限约 24.8 天，足够覆盖任何一次超时；不需要 BIGINT。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2e9a4c7b1f85'
down_revision: Union[str, Sequence[str], None] = '7c3b1e4a8d52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'messages',
        sa.Column('elapsed_ms', sa.Integer(), nullable=True,
                  comment='本轮整段耗时（毫秒，请求进路由到收尾；NULL=未记录）'),
    )
    # 列序落在表尾而不是模型里 model_name 之后：物理顺序不影响读写，不为对齐去重排整表。


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('messages', 'elapsed_ms')
