"""cột ip (IP hệ thống) cho alerts / alert_occurrences

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-25

Chỉ thêm cột (cho phép NULL), chạy lại an toàn. Giá trị cho dữ liệu cũ được ứng dụng điền khi khởi động
theo `labels.ip` trong config (trucca/ipaddr.py: refresh_ips).
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("alerts", "alert_occurrences"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS ip varchar(15)")


def downgrade() -> None:
    for table in ("alerts", "alert_occurrences"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS ip")
