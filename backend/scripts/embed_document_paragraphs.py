"""Backfill raw paragraph vectors from stored blocks. No OCR or summary calls.

python scripts/embed_document_paragraphs.py --source-type user_upload --owner-id UUID
python scripts/embed_document_paragraphs.py --source-type announcement --limit 10
"""

import argparse
from pathlib import Path
import sys
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import get_session_factory
from app.models import Document, DocumentVersion, DocumentBlock
from app.services.document_processing import ensure_paragraph_embeddings
from app.services.document_paragraph_embedding import completed_paragraph_version_ids
from remote_docuflow import add_remote_arguments, connection_settings
from sqlalchemy import select


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-type", choices=["announcement", "user_upload"], required=True
    )
    parser.add_argument("--owner-id", type=UUID)
    parser.add_argument("--version-id", type=UUID)
    parser.add_argument("--limit", type=int)
    add_remote_arguments(parser)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive.")
    with connection_settings(args):
        run(args)


def run(args):
    with get_session_factory()() as db:
        query = (
            select(DocumentVersion.id)
            .join(Document)
            .where(
                Document.source_type == args.source_type,
                Document.deleted_at.is_(None),
                DocumentVersion.is_current.is_(True),
                DocumentVersion.extraction_status == "completed",
                ~Document.name.ilike("%.zip"),
                select(DocumentBlock.id)
                .where(
                    DocumentBlock.version_id == DocumentVersion.id,
                    DocumentBlock.content != "",
                )
                .exists(),
            )
            .order_by(DocumentVersion.id)
        )
        if args.owner_id:
            query = query.where(Document.owner_id == args.owner_id)
        if args.version_id:
            query = query.where(DocumentVersion.id == args.version_id)
        ready = completed_paragraph_version_ids(db)
        if ready:
            query = query.where(DocumentVersion.id.not_in(ready))
        if args.limit:
            query = query.limit(args.limit)
        ids = db.scalars(query).all()
        db.commit()
        failures = 0
        for identifier in ids:
            try:
                version = db.get(DocumentVersion, identifier)
                print(identifier, ensure_paragraph_embeddings(db, version), flush=True)
            except Exception as error:
                failures += 1
                print(f"{identifier}: failed ({type(error).__name__})", file=sys.stderr)
        if failures:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
