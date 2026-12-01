import argparse
import sys
import uuid

from rag_lab.config import settings
from rag_lab.db import SessionLocal
from rag_lab.documents import DEV_TENANT_ID
from rag_lab.ingestion.coordinator import IngestionError, ingest_document_version
from rag_lab.models import Document
from rag_lab.storage_clients import create_storage_clients


def _document_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("document-id must be a valid UUID") from exc


def _positive_version(value: str) -> int:
    try:
        version = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("version must be a positive integer") from exc
    if version < 1:
        raise argparse.ArgumentTypeError("version must be a positive integer")
    return version


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m rag_lab.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest", help="index and publish one document version")
    ingest.add_argument("--document-id", required=True, type=_document_id)
    ingest.add_argument("--version", required=True, type=_positive_version)
    return parser


def run_ingestion(document_id: uuid.UUID, version: int) -> int:
    try:
        with (
            SessionLocal() as session,
            create_storage_clients(settings) as clients,
        ):
            result = ingest_document_version(
                session=session,
                object_storage=clients.object_storage,
                qdrant_client=clients.qdrant,
                document_id=document_id,
                version=version,
                tenant_id=DEV_TENANT_ID,
                app_settings=settings,
            )
            document = session.get(Document, document_id)
            active_version = document.active_version if document is not None else None
    except IngestionError as exc:
        print(f"ingestion failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ingestion failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"ingestion succeeded: document_id={result.document_id} "
        f"version={result.version} chunks={result.chunk_count} "
        f"status={result.status.value} active_version={active_version}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "ingest":
        return run_ingestion(args.document_id, args.version)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
