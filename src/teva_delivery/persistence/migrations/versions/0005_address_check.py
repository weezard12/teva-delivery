"""The shipping address check and a person's decision about it, on each order.

Revision ID: 0005
Revises: 0004
"""

from alembic import op
from sqlalchemy import JSON, Column, String

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", Column("address_level", String(20), nullable=True))
    op.add_column("orders", Column("address_check", JSON(), nullable=True))
    op.add_column("orders", Column("address_decision", String(30), nullable=True))
    op.add_column("orders", Column("address_review", JSON(), nullable=True))
    op.create_index("ix_orders_address_decision", "orders", ["address_decision"])


def downgrade() -> None:
    op.drop_index("ix_orders_address_decision", table_name="orders")
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_column("address_review")
        batch_op.drop_column("address_decision")
        batch_op.drop_column("address_check")
        batch_op.drop_column("address_level")
