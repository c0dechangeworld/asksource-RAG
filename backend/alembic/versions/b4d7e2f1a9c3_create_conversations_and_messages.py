"""create conversations / messages (RAG 问答历史落库)

Revision ID: b4d7e2f1a9c3
Revises: 9f00a19d92db
Create Date: 2026-11-20 11:20:35.412770

对话接口从"前端回传全量历史"改为服务端有状态：
- conversations：归属用户 + 标题 + 检索范围快照（kb_ids，NULL=名下全部库）+ 活跃时间。
  排序键是 last_message_at 而非 update_time，避免重命名把旧会话顶到列表最前。
- messages：会话内 role/content/seq，配 (conversation_id, seq) 唯一约束把并发写裁决
  下沉到 DB；citations 存 assistant 行的来源快照（回看逐字复现），status 允许
  failed/interrupted 保留已产出的部分正文（流式中断不白烧 token）。
游客问答不落这两张表（历史在浏览器 localStorage），故 user_id NOT NULL 无系统兜底值。
两表均为新建，无需非空列回填三步法。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision: str = 'b4d7e2f1a9c3'
down_revision: Union[str, Sequence[str], None] = '9f00a19d92db'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('conversations',
    sa.Column('user_id', sa.BigInteger(), nullable=False, comment='归属用户 ID（游客不落本表，会话仅登录态有）'),
    sa.Column('title', sa.String(length=255), nullable=False, comment='会话标题（首轮取问题前缀，可重命名）'),
    sa.Column('kb_ids', sa.JSON(), nullable=True, comment='检索范围库 ID 列表；NULL=全部库（建会话时固化）'),
    sa.Column('last_message_at', sa.DateTime(), nullable=False, comment='最后一条消息时间（会话列表排序键）'),
    sa.Column('message_count', sa.Integer(), server_default='0', nullable=False, comment='消息总数（含 user 与 assistant）'),
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('create_time', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.Column('update_time', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.Column('create_user_id', sa.BigInteger(), nullable=False, comment='创建人 ID'),
    sa.Column('create_by', sa.String(length=64), nullable=False, comment='创建人名称'),
    sa.Column('update_user_id', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('update_by', sa.String(length=64), nullable=True, comment='更新人名称'),
    sa.Column('del_flag', sa.Integer(), server_default='0', nullable=False, comment='删除标记：0-未删除，1-已删除'),
    sa.Column('version', sa.Integer(), server_default='0', nullable=False, comment='乐观锁版本号'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_conversations_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_conversations'))
    )
    op.create_index(op.f('ix_conversations_user_id'), 'conversations', ['user_id'], unique=False)
    op.create_table('messages',
    sa.Column('conversation_id', sa.BigInteger(), nullable=False, comment='所属会话'),
    sa.Column('role', sa.String(length=16), nullable=False, comment='角色：user / assistant'),
    sa.Column('content', mysql.MEDIUMTEXT(), nullable=False, comment='消息正文'),
    sa.Column('seq', sa.Integer(), nullable=False, comment='会话内序号，从 1 开始（上下文窗口与排序依据）'),
    sa.Column('citations', sa.JSON(), nullable=True, comment='来源快照（仅 assistant 行；回看时逐字复现引用）'),
    sa.Column('status', sa.String(length=16), server_default='ok', nullable=False, comment='产出状态：ok / failed / interrupted（后两者仍保留已产出的部分正文）'),
    sa.Column('model_name', sa.String(length=64), nullable=True, comment='产出该回答的模型名（审计留痕，user 行为 NULL）'),
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('create_time', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.Column('update_time', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.Column('create_user_id', sa.BigInteger(), nullable=False, comment='创建人 ID'),
    sa.Column('create_by', sa.String(length=64), nullable=False, comment='创建人名称'),
    sa.Column('update_user_id', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('update_by', sa.String(length=64), nullable=True, comment='更新人名称'),
    sa.Column('del_flag', sa.Integer(), server_default='0', nullable=False, comment='删除标记：0-未删除，1-已删除'),
    sa.Column('version', sa.Integer(), server_default='0', nullable=False, comment='乐观锁版本号'),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], name=op.f('fk_messages_conversation_id_conversations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_messages')),
    sa.UniqueConstraint('conversation_id', 'seq', name=op.f('uq_messages_conversation_id'))
    )
    op.create_index(op.f('ix_messages_conversation_id'), 'messages', ['conversation_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_messages_conversation_id'), table_name='messages')
    op.drop_table('messages')
    op.drop_index(op.f('ix_conversations_user_id'), table_name='conversations')
    op.drop_table('conversations')
