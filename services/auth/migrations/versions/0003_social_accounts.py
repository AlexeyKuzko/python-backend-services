"""Социальные аккаунты и регистрация без локального пароля."""

from alembic import op
import sqlalchemy as sa


revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    """Сохранить существующие пароли и добавить связи провайдеров."""
    op.alter_column("users", "password_hash", nullable=True)
    op.create_table(
        "social_accounts",
        sa.Column("user_id", sa.Uuid(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("provider", sa.String(16), primary_key=True),
        sa.Column("provider_user_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("provider", "provider_user_id",
                            name="uq_social_provider_user"),
    )


def downgrade():
    """Не терять аккаунты без пароля при возврате к прежней схеме."""
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM users WHERE password_hash IS NULL)"
    )):
        raise RuntimeError("Сначала установите пароли социальным аккаунтам")
    op.drop_table("social_accounts")
    op.alter_column("users", "password_hash", nullable=False)
