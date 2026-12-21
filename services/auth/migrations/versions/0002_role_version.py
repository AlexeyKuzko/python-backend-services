"""Версия роли для проверки актуальности кэша без массового удаления."""

from alembic import op
import sqlalchemy as sa


revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    """Добавить нулевую версию в том числе существующим ролям."""
    op.add_column("roles", sa.Column(
        "version", sa.BigInteger(), nullable=False,
        server_default=sa.text("0"),
    ))


def downgrade():
    """Удалить только служебный столбец, сохранив роли и назначения."""
    op.drop_column("roles", "version")
