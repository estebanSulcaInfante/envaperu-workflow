"""Backfill first KG labels for legacy Mesa identities.

Default mode is a read-only dry run. ``--apply`` commits one transaction and
is limited to ``INV-MESA-*`` units with zero label rows; existing, including
invalidated, labels are never replaced.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app, db
from app.services.scm_mesa_label_service import (
    backfill_missing_mesa_kg_labels,
    missing_mesa_kg_units_query,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        if not args.apply:
            candidate_count = len(db.session.scalars(missing_mesa_kg_units_query(limit=args.limit)).all())
            db.session.rollback()
            print({"mode": "dry-run", "count": candidate_count})
            return
        labels = backfill_missing_mesa_kg_labels(db.session, limit=args.limit)
        db.session.commit()
        print({"mode": "apply", "count": len(labels)})


if __name__ == "__main__":
    main()
