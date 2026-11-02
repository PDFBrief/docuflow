"""Standalone entry point for the page pipeline also used by notice collection.

From project root:
  backend/.venv/Scripts/python.exe backend/scripts/embed_document_pages.py --create-table
  backend/.venv/Scripts/python.exe backend/scripts/embed_document_pages.py --version-id UUID
  backend/.venv/Scripts/python.exe backend/scripts/embed_document_pages.py --all --limit 10

Use --create-table only for independent schema setup. For Alembic-managed
installations, run `alembic upgrade head` from backend instead. Re-running a
version regenerates its summaries/vectors and updates its existing page keys.
No action is performed unless this script or the new service is called.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.document_page_embedding import main


if __name__ == "__main__":
    main()
