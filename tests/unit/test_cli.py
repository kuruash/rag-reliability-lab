import uuid

from rag_lab import cli
from rag_lab.ingestion.coordinator import IngestionResult
from rag_lab.models import VersionStatus


def test_cli_validates_ingest_arguments() -> None:
    parser = cli.build_parser()

    args = parser.parse_args(
        ["ingest", "--document-id", "00000000-0000-0000-0000-000000000001", "--version", "2"]
    )

    assert args.document_id == uuid.UUID("00000000-0000-0000-0000-000000000001")
    assert args.version == 2


def test_cli_delegates_to_coordinator_and_reports_active_version(monkeypatch, capsys) -> None:
    document_id = uuid.uuid4()

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, model, identifier):
            return type("DocumentState", (), {"active_version": 1})()

    class FakeSessions:
        def __call__(self):
            return FakeSession()

    class FakeClients:
        object_storage = object()
        qdrant = object()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr(cli, "SessionLocal", FakeSessions())
    monkeypatch.setattr(cli, "create_storage_clients", lambda settings: FakeClients())
    monkeypatch.setattr(
        cli,
        "ingest_document_version",
        lambda **kwargs: IngestionResult(
            document_id=document_id,
            version=1,
            chunk_count=3,
            index_config_hash="a" * 64,
            status=VersionStatus.ACTIVE,
        ),
    )

    assert cli.run_ingestion(document_id, 1) == 0
    output = capsys.readouterr().out
    assert f"document_id={document_id}" in output
    assert "active_version=1" in output
