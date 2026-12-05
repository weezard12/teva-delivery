"""Packing clips and package photos

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05 23:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "recordings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("fulfillment_id", ID, nullable=False),
        sa.Column("actor", sa.String(length=256), nullable=False),
        sa.Column("station", sa.String(length=60), nullable=True),
        sa.Column("mime", sa.String(length=120), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.String(length=30), nullable=True),
        sa.Column("expected_pieces", sa.Integer(), nullable=True),
        sa.Column("pieces", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("object_key", sa.String(length=300), nullable=True),
        sa.Column("poster_key", sa.String(length=300), nullable=True),
        sa.Column("seekable", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(length=60), nullable=True),
        sa.Column("last_piece_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["fulfillment_id"],
            ["fulfillments.id"],
            name=op.f("fk_recordings_fulfillment_id_fulfillments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recordings")),
    )
    op.create_index(
        op.f("ix_recordings_fulfillment_id"), "recordings", ["fulfillment_id"], unique=False
    )
    op.create_index(op.f("ix_recordings_actor"), "recordings", ["actor"], unique=False)
    op.create_index(op.f("ix_recordings_started_at"), "recordings", ["started_at"], unique=False)
    op.create_index(
        "ix_recordings_state_last", "recordings", ["state", "last_piece_at"], unique=False
    )
    op.create_table(
        "recording_pieces",
        sa.Column("recording_id", sa.String(length=36), nullable=False),
        sa.Column("seq", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["recording_id"],
            ["recordings.id"],
            name=op.f("fk_recording_pieces_recording_id_recordings"),
        ),
        sa.PrimaryKeyConstraint("recording_id", "seq", name=op.f("pk_recording_pieces")),
    )
    op.create_table(
        "recording_orders",
        sa.Column("recording_id", sa.String(length=36), nullable=False),
        sa.Column("order_id", sa.String(length=40), nullable=False),
        sa.ForeignKeyConstraint(
            ["recording_id"],
            ["recordings.id"],
            name=op.f("fk_recording_orders_recording_id_recordings"),
        ),
        sa.PrimaryKeyConstraint("recording_id", "order_id", name=op.f("pk_recording_orders")),
    )
    op.create_index(
        op.f("ix_recording_orders_order_id"), "recording_orders", ["order_id"], unique=False
    )
    op.create_table(
        "package_photos",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("fulfillment_id", ID, nullable=False),
        sa.Column("actor", sa.String(length=256), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("object_key", sa.String(length=300), nullable=True),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["fulfillment_id"],
            ["fulfillments.id"],
            name=op.f("fk_package_photos_fulfillment_id_fulfillments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_package_photos")),
    )
    op.create_index(
        op.f("ix_package_photos_fulfillment_id"),
        "package_photos",
        ["fulfillment_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_package_photos_taken_at"), "package_photos", ["taken_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_package_photos_taken_at"), table_name="package_photos")
    op.drop_index(op.f("ix_package_photos_fulfillment_id"), table_name="package_photos")
    op.drop_table("package_photos")
    op.drop_index(op.f("ix_recording_orders_order_id"), table_name="recording_orders")
    op.drop_table("recording_orders")
    op.drop_table("recording_pieces")
    op.drop_index("ix_recordings_state_last", table_name="recordings")
    op.drop_index(op.f("ix_recordings_started_at"), table_name="recordings")
    op.drop_index(op.f("ix_recordings_actor"), table_name="recordings")
    op.drop_index(op.f("ix_recordings_fulfillment_id"), table_name="recordings")
    op.drop_table("recordings")
