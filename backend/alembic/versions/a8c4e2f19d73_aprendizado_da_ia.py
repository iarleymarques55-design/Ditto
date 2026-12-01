"""aprendizado da ia

Revision ID: a8c4e2f19d73
Revises: f3a9c2d1b7e4
Create Date: 2026-11-27 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a8c4e2f19d73"
down_revision: Union[str, Sequence[str], None] = "f3a9c2d1b7e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # O Criar com IA aprende com cada pedido da conta: caminhos, botões mortos e respostas
    op.create_table(
        "ai_lessons",
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "path",
                "dead_end",
                "answer",
                name="ailessonkind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("text", sa.String(length=400), nullable=False),
        sa.Column("answer", sa.String(length=300), nullable=True),
        sa.Column("successes", sa.Integer(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
        sa.Column("flow_id", sa.Uuid(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_ai_lessons_owner_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["flow_id"],
            ["flows.id"],
            name=op.f("fk_ai_lessons_flow_id_flows"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_lessons")),
        sa.UniqueConstraint(
            "owner_id", "host", "kind", "key", name="uq_ai_lessons_owner_host_kind_key"
        ),
    )
    op.create_index(op.f("ix_ai_lessons_owner_id"), "ai_lessons", ["owner_id"], unique=False)
    op.create_index(op.f("ix_ai_lessons_flow_id"), "ai_lessons", ["flow_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_ai_lessons_flow_id"), table_name="ai_lessons")
    op.drop_index(op.f("ix_ai_lessons_owner_id"), table_name="ai_lessons")
    op.drop_table("ai_lessons")
