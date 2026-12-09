import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_lab.models import Tenant
from rag_lab.tenant_bootstrap import TenantBootstrapError, create_tenant

pytestmark = pytest.mark.integration


def test_create_tenant_persists_only_the_requested_tenant(database_engine) -> None:
    tenant_id = uuid.uuid4()
    name = f"E2E bootstrap {uuid.uuid4()}"

    with Session(database_engine) as session:
        with session.begin():
            result = create_tenant(session, tenant_id=tenant_id, name=name)

    with Session(database_engine) as session:
        tenant = session.get(Tenant, tenant_id)
        assert tenant is not None
        assert tenant.name == name
        assert result.tenant_id == tenant_id
        assert session.scalar(select(Tenant.id).where(Tenant.name == name)) == tenant_id
        assert session.query(Tenant).count() >= 1


def test_create_tenant_rejects_duplicate_id_and_name(database_engine) -> None:
    tenant_id = uuid.uuid4()
    name = f"Duplicate bootstrap {uuid.uuid4()}"

    with Session(database_engine) as session:
        with session.begin():
            create_tenant(session, tenant_id=tenant_id, name=name)

    with Session(database_engine) as session:
        with pytest.raises(TenantBootstrapError, match="tenant ID already exists"):
            with session.begin():
                create_tenant(session, tenant_id=tenant_id, name=f"other-{uuid.uuid4()}")

    with Session(database_engine) as session:
        with pytest.raises(TenantBootstrapError, match="tenant name already exists"):
            with session.begin():
                create_tenant(session, tenant_id=uuid.uuid4(), name=name)


def test_create_tenant_rolls_back_failed_transaction(database_engine) -> None:
    existing_id = uuid.uuid4()
    existing_name = f"Rollback bootstrap {uuid.uuid4()}"
    attempted_id = uuid.uuid4()

    with Session(database_engine) as session:
        with session.begin():
            create_tenant(session, tenant_id=existing_id, name=existing_name)

    with Session(database_engine) as session:
        with pytest.raises(TenantBootstrapError):
            with session.begin():
                create_tenant(session, tenant_id=attempted_id, name=existing_name)

    with Session(database_engine) as session:
        assert session.get(Tenant, attempted_id) is None


def test_concurrent_create_tenant_has_one_owner(database_engine) -> None:
    tenant_id = uuid.uuid4()
    name = f"Concurrent bootstrap {uuid.uuid4()}"
    barrier = Barrier(2)

    def create() -> str:
        try:
            with Session(database_engine) as session:
                barrier.wait()
                with session.begin():
                    result = create_tenant(session, tenant_id=tenant_id, name=name)
                return str(result.tenant_id)
        except TenantBootstrapError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create(), range(2)))

    with Session(database_engine) as session:
        owners = session.scalars(select(Tenant).where(Tenant.id == tenant_id)).all()
        assert len(owners) == 1
    assert results.count(str(tenant_id)) == 1
    assert results.count("conflict") == 1
