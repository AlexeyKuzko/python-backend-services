"""Версия назначений пользователя для отзыва устаревшего кэша прав."""

from alembic import op
import sqlalchemy as sa


revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    """Добавить нулевую версию, сохранив пользователей и назначения."""
    op.add_column("users", sa.Column(
        "roles_version", sa.BigInteger(), nullable=False,
        server_default=sa.text("0"),
    ))


def downgrade():
    """Удалить только служебную версию назначений."""
    op.drop_column("users", "roles_version")
