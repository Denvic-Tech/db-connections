from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import ValidationError

from db_connection import (
    AllowAllAccessPolicy,
    ConnectionDraft,
    DBConnectionSettings,
    ValidationFailedError,
    build_default_registry,
)
from db_connection.application.service import ConnectionService
from db_connection.application.validation import ValidationService
from db_connection.connectors import iceberg as iceberg_module
from db_connection.connectors.iceberg import (
    IcebergConnector,
    IcebergProperties,
    IcebergRestCatalogProperties,
    IcebergSqlCatalogProperties,
    build_iceberg_catalog_properties,
)
from db_connection.domain.entities import ValidatedConnection


class FakeCatalog:
    instances: ClassVar[list[FakeCatalog]] = []

    def __init__(self, name: str, **properties: Any) -> None:
        self.name = name
        self.properties = properties
        self.calls: list[tuple[str, Any]] = []
        self.closed = False
        FakeCatalog.instances.append(self)

    def list_namespaces(self) -> list[tuple[str, ...]]:
        self.calls.append(("list_namespaces", None))
        return []

    def list_tables(self, namespace: str) -> list[tuple[str, ...]]:
        self.calls.append(("list_tables", namespace))
        return []

    def close(self) -> None:
        self.closed = True


class FailingCatalog(FakeCatalog):
    def list_namespaces(self) -> list[tuple[str, ...]]:
        raise RuntimeError("401 Unauthorized for token super-secret-token")


@pytest.fixture
def fake_catalog_class(monkeypatch) -> type[FakeCatalog]:
    FakeCatalog.instances = []
    monkeypatch.setattr(iceberg_module, "_resolve_catalog_class", lambda _catalog_type: FakeCatalog)
    return FakeCatalog


def _rest_properties(**overrides: Any) -> dict[str, Any]:
    return {
        "catalog_type": "rest",
        "uri": "https://iceberg.example.test/catalog",
        **overrides,
    }


def _validate(properties: dict[str, Any], secrets: dict[str, Any] | None = None) -> ValidatedConnection:
    return ValidationService(build_default_registry()).validate(
        ConnectionDraft(
            name="lakehouse",
            kind="lakehouse",
            type="iceberg",
            properties=properties,
            secrets=secrets or {},
        )
    )


def _sqlite_properties(database: Path, **overrides: Any) -> dict[str, Any]:
    return {
        "catalog_type": "sql",
        "drivername": "sqlite",
        "database": str(database),
        **overrides,
    }


def test_default_registry_exposes_iceberg_as_lakehouse_type() -> None:
    registry = build_default_registry()

    kind = registry.get_kind("lakehouse")
    spec = registry.get_type("iceberg")

    assert "list_tables" in kind.capabilities
    assert spec.kind == "lakehouse"
    assert spec.default_driver is None
    assert spec.connector_factory is IcebergConnector
    assert spec.capabilities == {"check", "client", "list_tables"}


def test_iceberg_properties_select_model_by_catalog_type() -> None:
    rest = IcebergProperties.model_validate(_rest_properties()).root
    sql = IcebergProperties.model_validate(_sqlite_properties(Path("catalog.db"))).root

    assert isinstance(rest, IcebergRestCatalogProperties)
    assert isinstance(sql, IcebergSqlCatalogProperties)
    assert sql.init_catalog_tables is False


@pytest.mark.parametrize(
    "properties",
    [
        {"catalog_type": "glue", "uri": "https://glue.example.test"},
        {"uri": "https://iceberg.example.test"},
        _rest_properties(unexpected="value"),
    ],
)
def test_iceberg_properties_reject_unknown_catalog_payloads(properties: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        IcebergProperties.model_validate(properties)


def test_validation_service_rejects_iceberg_under_wrong_kind() -> None:
    with pytest.raises(ValidationFailedError):
        ValidationService(build_default_registry()).validate(
            ConnectionDraft(name="lakehouse", kind="file", type="iceberg", properties=_rest_properties())
        )


def test_build_rest_catalog_properties_maps_auth_tls_and_storage() -> None:
    config = build_iceberg_catalog_properties(
        _rest_properties(
            warehouse="analytics",
            oauth2_server_uri="https://auth.example.test/token",
            scope="catalog",
            verify=False,
            storage={"endpoint_url": "http://minio:9000", "region_name": "us-east-1"},
        ),
        {
            "credential": "client-id:client-secret",
            "token": "bearer-token",
            "s3_access_key_id": "access-key",
            "s3_secret_access_key": "secret-key",
        },
    )

    assert config == {
        "uri": "https://iceberg.example.test/catalog",
        "warehouse": "analytics",
        "oauth2-server-uri": "https://auth.example.test/token",
        "scope": "catalog",
        "token": "bearer-token",
        "credential": "client-id:client-secret",
        "ssl": {"cabundle": False},
        "s3.access-key-id": "access-key",
        "s3.secret-access-key": "secret-key",
        "s3.endpoint": "http://minio:9000",
        "s3.region": "us-east-1",
    }


def test_build_rest_catalog_properties_omits_unset_values() -> None:
    assert build_iceberg_catalog_properties(_rest_properties(), {}) == {
        "uri": "https://iceberg.example.test/catalog",
    }


def test_build_sql_catalog_properties_renders_uri_with_password() -> None:
    config = build_iceberg_catalog_properties(
        {
            "catalog_type": "sql",
            "drivername": "postgresql+psycopg",
            "host": "db.example.test",
            "port": 5432,
            "username": "iceberg",
            "database": "catalog",
            "warehouse": "s3://warehouse",
        },
        {"password": "p@ss"},
    )

    assert config == {
        "uri": "postgresql+psycopg://iceberg:p%40ss@db.example.test:5432/catalog",
        "init_catalog_tables": "false",
        "warehouse": "s3://warehouse",
    }


async def test_get_client_instantiates_catalog_with_stored_name_and_properties(fake_catalog_class) -> None:
    connection = _validate(_rest_properties(catalog_name="prod"), {"token": "bearer-token"})

    catalog = await IcebergConnector().get_client(connection)

    assert isinstance(catalog, fake_catalog_class)
    assert catalog.name == "prod"
    assert catalog.properties == {"uri": "https://iceberg.example.test/catalog", "token": "bearer-token"}


async def test_check_lists_namespaces_and_closes_catalog(fake_catalog_class) -> None:
    result = await IcebergConnector().check(_validate(_rest_properties()))

    assert result.connected is True
    [catalog] = fake_catalog_class.instances
    assert catalog.calls == [("list_namespaces", None)]
    assert catalog.closed is True


async def test_check_lists_tables_for_configured_namespace(fake_catalog_class) -> None:
    result = await IcebergConnector().check(_validate(_rest_properties(namespace="analytics.events")))

    assert result.connected is True
    [catalog] = fake_catalog_class.instances
    assert catalog.calls == [("list_tables", "analytics.events")]


async def test_check_failure_does_not_expose_exception_text(monkeypatch) -> None:
    monkeypatch.setattr(iceberg_module, "_resolve_catalog_class", lambda _catalog_type: FailingCatalog)

    result = await IcebergConnector().check(_validate(_rest_properties(), {"token": "super-secret-token"}))

    assert result.connected is False
    assert result.exception == "RuntimeError"
    assert "super-secret-token" not in (result.message or "")


async def test_sqlite_sql_catalog_check_with_initialized_tables(tmp_path: Path) -> None:
    connection = _validate(_sqlite_properties(tmp_path / "catalog.db", init_catalog_tables=True))

    result = await IcebergConnector().check(connection)

    assert result.connected is True


async def test_sqlite_sql_catalog_check_does_not_create_tables_by_default(tmp_path: Path) -> None:
    database = tmp_path / "catalog.db"

    result = await IcebergConnector().check(_validate(_sqlite_properties(database)))
    retry = await IcebergConnector().check(_validate(_sqlite_properties(database)))

    assert result.connected is False
    assert retry.connected is False


async def test_service_check_payload_dispatches_to_iceberg_connector(tmp_path: Path) -> None:
    def unexpected_uow_factory():
        raise AssertionError("Unit of work factory should not be called in this test.")

    service = ConnectionService(
        settings=DBConnectionSettings(),
        registry=build_default_registry(),
        uow_factory=unexpected_uow_factory,
        access_policy=AllowAllAccessPolicy(),
    )

    result = await service.check_payload(
        ConnectionDraft(
            name="lakehouse",
            kind="lakehouse",
            type="iceberg",
            properties=_sqlite_properties(tmp_path / "catalog.db", init_catalog_tables=True),
        )
    )

    assert result.connected is True
    assert result.name == "lakehouse"
