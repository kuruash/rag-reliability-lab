import argparse
import os
import sys
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.orm import Session

from rag_lab.config import settings, validate_startup_configuration
from rag_lab.db import SessionLocal
from rag_lab.dispatcher import OutboxDispatcher
from rag_lab.documents import DEV_TENANT_ID
from rag_lab.experiments.batch import (
    DEFAULT_REPETITIONS,
    SUPPORTED_BATCH_SCENARIOS,
    BatchError,
    BatchOutputError,
    run_batch,
)
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.reporting import ExperimentReporter, ReportError
from rag_lab.ingestion.coordinator import IngestionError, ingest_document_version
from rag_lab.models import Document
from rag_lab.object_cleanup import DocumentObjectReconciler
from rag_lab.observability import configure_logging
from rag_lab.provisioning import (
    ProvisioningError,
    provision_external_identity,
    reactivate_external_identity,
    revoke_external_identity,
)
from rag_lab.reconciliation import QdrantReconciler, ReconciliationError
from rag_lab.redis_streams import RedisStreamConsumer, RedisStreamPublisher, create_redis_client
from rag_lab.storage_clients import create_storage_clients
from rag_lab.tenant_bootstrap import (
    TenantBootstrapError,
    create_tenant,
    validate_tenant_name,
)
from rag_lab.worker import IngestionWorker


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


def _tenant_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("tenant-id must be a valid UUID") from exc


def _tenant_name(value: str) -> str:
    try:
        return validate_tenant_name(value)
    except TenantBootstrapError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m rag_lab.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest", help="index and publish one document version")
    ingest.add_argument("--document-id", required=True, type=_document_id)
    ingest.add_argument("--version", required=True, type=_positive_version)
    dispatch = commands.add_parser("dispatch", help="publish durable outbox events to Redis")
    mode = dispatch.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="publish one bounded batch")
    mode.add_argument("--poll", action="store_true", help="poll until interrupted")
    worker = commands.add_parser("worker", help="consume ingestion events from Redis")
    worker_mode = worker.add_mutually_exclusive_group(required=True)
    worker_mode.add_argument("--once", action="store_true", help="process one bounded batch")
    worker_mode.add_argument("--poll", action="store_true", help="poll until interrupted")
    reconcile = commands.add_parser("reconcile", help="inspect or remove obsolete Qdrant points")
    reconcile_mode = reconcile.add_mutually_exclusive_group(required=True)
    reconcile_mode.add_argument("--dry-run", action="store_true", help="report candidates only")
    reconcile_mode.add_argument("--execute", action="store_true", help="delete safe candidates")
    report = commands.add_parser("report", help="generate reports from persisted experiment runs")
    report.add_argument(
        "--run-id",
        required=True,
        action="append",
        type=_document_id,
        help="persisted experiment run UUID; repeat to include multiple runs",
    )
    batch = commands.add_parser(
        "batch", help="run supported control/fault comparisons and write research artifacts"
    )
    batch.add_argument(
        "--scenario",
        action="append",
        choices=SUPPORTED_BATCH_SCENARIOS,
        help="scenario to include; repeat this option (default: both supported scenarios)",
    )
    batch.add_argument("--repetitions", type=int, default=DEFAULT_REPETITIONS)
    batch.add_argument("--base-seed", type=int, default=42)
    batch.add_argument("--output-dir", required=True, type=Path)
    batch.add_argument(
        "--normal-database-url",
        default=os.getenv("RAG_LAB_NORMAL_DATABASE_URL"),
        help="normal development database URL used only to verify isolation",
    )
    batch.add_argument(
        "--overwrite",
        action="store_true",
        help="explicitly replace existing research artifacts in the output directory",
    )
    report.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="explicit directory in which JSON and Markdown reports are written",
    )
    tenant = commands.add_parser(
        "create-tenant", help="create one tenant using an explicit operator-supplied identity"
    )
    tenant.add_argument("--tenant-id", required=True, type=_tenant_id)
    tenant.add_argument("--name", required=True, type=_tenant_name)
    provision = commands.add_parser(
        "provision-user", help="provision one verified external identity into an existing tenant"
    )
    provision.add_argument("--issuer", required=True, help="exact verified JWT issuer URL")
    provision.add_argument("--subject", required=True, help="exact verified JWT subject")
    provision.add_argument("--tenant-id", required=True, type=_tenant_id)
    provision.add_argument(
        "--email",
        required=True,
        help="local metadata for the user; it is not used as the identity key",
    )
    provision.add_argument("--role", required=True, choices=("member", "admin"))
    revoke = commands.add_parser(
        "revoke-user", help="disable one external identity mapping without deleting its local user"
    )
    revoke.add_argument("--issuer", required=True, help="exact verified JWT issuer URL")
    revoke.add_argument("--subject", required=True, help="exact verified JWT subject")
    reactivate = commands.add_parser(
        "reactivate-user", help="reactivate one revoked identity under its original tenant"
    )
    reactivate.add_argument("--issuer", required=True, help="exact verified JWT issuer URL")
    reactivate.add_argument("--subject", required=True, help="exact verified JWT subject")
    reactivate.add_argument("--tenant-id", required=True, type=_tenant_id)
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
    if args.command == "dispatch":
        return run_dispatch(poll=args.poll)
    if args.command == "worker":
        return run_worker(poll=args.poll)
    if args.command == "reconcile":
        return run_reconcile(dry_run=args.dry_run)
    if args.command == "report":
        return run_report(run_ids=args.run_id, output_dir=args.output_dir)
    if args.command == "batch":
        return run_experiment_batch(
            scenarios=args.scenario,
            repetitions=args.repetitions,
            base_seed=args.base_seed,
            output_dir=args.output_dir,
            normal_database_url=args.normal_database_url,
            overwrite=args.overwrite,
        )
    if args.command == "create-tenant":
        return run_create_tenant(tenant_id=args.tenant_id, name=args.name)
    if args.command == "provision-user":
        return run_provision_user(
            issuer=args.issuer,
            subject=args.subject,
            tenant_id=args.tenant_id,
            email=args.email,
            role=args.role,
        )
    if args.command == "revoke-user":
        return run_revoke_user(issuer=args.issuer, subject=args.subject)
    if args.command == "reactivate-user":
        return run_reactivate_user(
            issuer=args.issuer,
            subject=args.subject,
            tenant_id=args.tenant_id,
        )
    return 2


def run_create_tenant(
    *,
    tenant_id: uuid.UUID,
    name: str,
    session_factory: Callable[[], Session] = SessionLocal,
) -> int:
    try:
        with session_factory() as session:
            with session.begin():
                result = create_tenant(session, tenant_id=tenant_id, name=name)
    except TenantBootstrapError as exc:
        print(f"tenant creation failed: {exc}", file=sys.stderr)
        return 1
    print(f"tenant created: tenant_id={result.tenant_id} name={result.name}")
    return 0


def run_provision_user(
    *,
    issuer: str,
    subject: str,
    tenant_id: uuid.UUID,
    email: str,
    role: str,
    session_factory: Callable[[], Session] = SessionLocal,
) -> int:
    try:
        with session_factory() as session:
            result = provision_external_identity(
                session,
                issuer=issuer,
                subject=subject,
                tenant_id=tenant_id,
                email=email,
                role=role,
            )
            session.commit()
    except ProvisioningError as exc:
        print(f"user provisioning failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"user provisioning {'created' if result.created else 'already present'}: "
        f"user_id={result.user_id} tenant_id={result.tenant_id} role={role}"
    )
    return 0


def run_revoke_user(
    *,
    issuer: str,
    subject: str,
    session_factory: Callable[[], Session] = SessionLocal,
) -> int:
    try:
        with session_factory() as session:
            result = revoke_external_identity(session, issuer=issuer, subject=subject)
            session.commit()
    except ProvisioningError as exc:
        print(f"user revocation failed: {exc}", file=sys.stderr)
        return 1
    print(
        "user revocation "
        f"{'completed' if result.revoked else 'already inactive'}"
        + (f": user_id={result.user_id}" if result.user_id is not None else "")
    )
    return 0


def run_reactivate_user(
    *,
    issuer: str,
    subject: str,
    tenant_id: uuid.UUID,
    session_factory: Callable[[], Session] = SessionLocal,
) -> int:
    try:
        with session_factory() as session:
            result = reactivate_external_identity(
                session,
                issuer=issuer,
                subject=subject,
                tenant_id=tenant_id,
            )
            session.commit()
    except ProvisioningError as exc:
        print(f"user reactivation failed: {exc}", file=sys.stderr)
        return 1
    print(
        "user reactivation "
        f"{'completed' if result.revoked else 'already active'}"
        + (f": user_id={result.user_id}" if result.user_id is not None else "")
    )
    return 0


def run_report(*, run_ids: list[uuid.UUID], output_dir: Path) -> int:
    """Generate reports from persisted rows without executing scenarios."""

    persistence = ExperimentPersistence(lambda: SessionLocal())
    try:
        json_path, markdown_path = ExperimentReporter(persistence).write_reports(
            run_ids, output_dir
        )
    except (ReportError, ValueError) as exc:
        print(f"report failed: {exc}", file=sys.stderr)
        return 1
    print(f"report written: json={json_path} markdown={markdown_path}")
    return 0


def run_experiment_batch(
    *,
    scenarios: list[str] | None,
    repetitions: int,
    base_seed: int,
    output_dir: Path,
    normal_database_url: str | None,
    overwrite: bool = False,
) -> int:
    """Execute supported comparisons and write the research artifacts."""

    if not normal_database_url:
        print(
            "batch failed: --normal-database-url or RAG_LAB_NORMAL_DATABASE_URL is required",
            file=sys.stderr,
        )
        return 1
    try:
        _, paths = run_batch(
            settings=settings,
            session_factory=SessionLocal,
            normal_database_url=normal_database_url,
            scenarios=scenarios or SUPPORTED_BATCH_SCENARIOS,
            repetitions=repetitions,
            base_seed=base_seed,
            output_dir=output_dir,
            overwrite=overwrite,
        )
    except (BatchError, BatchOutputError, ValueError) as exc:
        print(f"batch failed: {exc}", file=sys.stderr)
        return 1
    print(f"research artifacts written: json={paths[0]} markdown={paths[1]}")
    return 0


def run_dispatch(*, poll: bool) -> int:
    configure_logging()
    validate_startup_configuration(settings, role="dispatcher")
    redis_client = create_redis_client(settings)
    try:
        publisher = RedisStreamPublisher(redis_client, settings)
        dispatcher = OutboxDispatcher(publisher=publisher, config=settings)
        if not poll:
            report = dispatcher.dispatch_once()
            print(
                f"dispatch complete: claimed={report.claimed} "
                f"published={report.published} failed={report.failed}"
            )
            return 0 if report.failed == 0 else 1
        stop_event = threading.Event()
        try:
            dispatcher.run_poll(stop_event)
        except KeyboardInterrupt:
            stop_event.set()
            print("dispatch stopped")
        return 0
    except Exception as exc:
        print(f"dispatch failed: {exc}", file=sys.stderr)
        return 1
    finally:
        redis_client.close()


def run_worker(*, poll: bool) -> int:
    configure_logging()
    validate_startup_configuration(settings, role="worker")
    redis_client = create_redis_client(settings)
    try:
        with create_storage_clients(settings) as clients:
            worker = IngestionWorker(
                redis_consumer=RedisStreamConsumer(redis_client, settings),
                object_storage=clients.object_storage,
                qdrant_client=clients.qdrant,
                config=settings,
            )
            if not poll:
                report = worker.run_once()
                print(
                    f"worker complete: read={report.read} completed={report.completed} "
                    f"acknowledged={report.acknowledged} deferred={report.deferred} "
                    f"failed={report.failed} rejected={report.rejected}"
                )
                return 0 if report.failed == 0 else 1
            stop_event = threading.Event()
            try:
                worker.run_poll(stop_event)
            except KeyboardInterrupt:
                stop_event.set()
                print("worker stopped")
            return 0
    except Exception as exc:
        print(f"worker failed: {exc}", file=sys.stderr)
        return 1
    finally:
        redis_client.close()


def run_reconcile(*, dry_run: bool) -> int:
    configure_logging()
    validate_startup_configuration(settings, role="worker")
    try:
        with create_storage_clients(settings) as clients:
            qdrant_error = None
            try:
                report = QdrantReconciler(qdrant_client=clients.qdrant, config=settings).reconcile(
                    dry_run=dry_run
                )
            except ReconciliationError as exc:
                qdrant_error = str(exc)
                report = None
            object_report = DocumentObjectReconciler(
                object_storage=clients.object_storage,
                session_factory=SessionLocal,
                config=settings,
            ).reconcile(dry_run=dry_run)
        mode = "dry-run" if dry_run else "execute"
        qdrant_summary = (
            f"qdrant_error={qdrant_error}"
            if qdrant_error is not None
            else f"examined={report.examined} eligible={report.eligible} "
            f"deleted={report.deleted} skipped={report.skipped} failed={report.failed}"
        )
        print(
            f"reconcile {mode}: qdrant_{qdrant_summary}; "
            f"objects_examined={object_report.examined} objects_eligible={object_report.eligible} "
            f"objects_deleted={object_report.deleted} objects_skipped={object_report.skipped} "
            f"objects_failed={object_report.failed}"
        )
        return 0 if qdrant_error is None and object_report.failed == 0 else 1
    except Exception as exc:
        print(f"reconcile failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
