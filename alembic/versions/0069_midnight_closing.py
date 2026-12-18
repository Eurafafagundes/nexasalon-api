"""Allow exclusive midnight closing for businesses and individual shifts."""
from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None


def _replace(check: str) -> None:
    business = op.f("ck_business_hours_business_hours_open_consistency")
    working = op.f("ck_working_hours_start_before_end")
    op.drop_constraint(business, "business_hours", type_="check")
    op.create_check_constraint(
        business, "business_hours",
        "(is_open = false AND start_time IS NULL AND end_time IS NULL) OR "
        f"(is_open = true AND start_time IS NOT NULL AND end_time IS NOT NULL AND ({check}))",
    )
    op.drop_constraint(working, "working_hours", type_="check")
    op.create_check_constraint(working, "working_hours", check)


def upgrade() -> None:
    _replace("start_time < end_time OR (end_time = TIME '00:00' AND start_time > TIME '00:00')")


def downgrade() -> None:
    # The validated constraints also guard against concurrent writes and rows hidden by RLS.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM business_hours WHERE end_time = TIME '00:00')
               OR EXISTS (SELECT FROM working_hours WHERE end_time = TIME '00:00') THEN
                RAISE EXCEPTION 'Cannot downgrade 0069: midnight closing times exist';
            END IF;
        END $$;
    """)
    _replace("start_time < end_time")
