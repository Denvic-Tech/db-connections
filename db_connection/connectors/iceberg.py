from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ..connectors.base import Connector
from ..domain.entities import ConnectionCheckResult, ValidatedConnection
from ..errors import InfrastructureError


class IcebergS3StorageProperties(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint_url: str | None = Field(default=None, description="S3-compatible endpoint for table data files")
    region_name: str | None = Field(default=None, description="S3 region for table data files")


class IcebergRestCatalogProperties(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog_type: Literal["rest"]
    uri: str = Field(..., min_length=1, description="Iceberg REST catalog base URI")
    catalog_name: str = Field(default="default", min_length=1, description="Catalog name passed to pyiceberg")
    warehouse: str | None = Field(default=None, description="Warehouse identifier or location")
    oauth2_server_uri: str | None = Field(default=None, description="OAuth2 token endpoint")
    scope: str | None = Field(default=None, description="OAuth2 scope")
    verify: bool = Field(default=True, description="Verify the catalog TLS certificate")
    namespace: str | None = Field(default=None, description="Namespace used by the connectivity check")
    storage: IcebergS3StorageProperties | None = None


class IcebergSqlCatalogProperties(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog_type: Literal["sql"]
    drivername: str = Field(..., min_length=1, description="SQLAlchemy driver name, e.g. 'postgresql+psycopg'")
    host: str | None = None
    port: int | None = None
    username: str | None = None
    database: str = Field(..., min_length=1, description="Catalog database name or SQLite file path")
    catalog_name: str = Field(default="default", min_length=1, description="Catalog name passed to pyiceberg")
    warehouse: str | None = Field(default=None, description="Warehouse location for new tables")
    init_catalog_tables: bool = Field(
        default=False,
        description="Create pyiceberg catalog tables in the database when they are missing",
    )
    namespace: str | None = Field(default=None, description="Namespace used by the connectivity check")
    storage: IcebergS3StorageProperties | None = None


IcebergCatalogProperties = IcebergRestCatalogProperties | IcebergSqlCatalogProperties


class IcebergProperties(RootModel[Annotated[IcebergCatalogProperties, Field(discriminator="catalog_type")]]):
    pass


class IcebergSecrets(BaseModel):
    token: str | None = None
    credential: str | None = None
    password: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    s3_session_token: str | None = None


class IcebergConnector(Connector):
    async def check(self, connection: ValidatedConnection) -> ConnectionCheckResult:
        return await asyncio.to_thread(self._check_blocking, connection)

    async def get_client(self, connection: ValidatedConnection) -> Any:
        return await asyncio.to_thread(self._get_client_blocking, connection)

    def _check_blocking(self, connection: ValidatedConnection) -> ConnectionCheckResult:
        try:
            namespace = resolve_iceberg_catalog_properties(connection.properties).namespace
            catalog = self._get_client_blocking(connection)
            try:
                if namespace:
                    catalog.list_tables(namespace)
                else:
                    catalog.list_namespaces()
            finally:
                catalog.close()
            return ConnectionCheckResult(
                name=connection.name,
                connected=True,
                message="Connection to Iceberg catalog successful.",
            )
        except Exception as exc:
            return self._check_failure_result(
                connection,
                exc,
                message="Iceberg catalog connectivity check failed.",
                exception=type(exc).__name__,
            )

    def _get_client_blocking(self, connection: ValidatedConnection) -> Any:
        props = resolve_iceberg_catalog_properties(connection.properties)
        catalog_class = _resolve_catalog_class(props.catalog_type)
        config = build_iceberg_catalog_properties(
            props.model_dump(mode="python"),
            {} if connection.secrets is None else connection.secrets.model_dump(),
        )
        # Instantiate the catalog class directly: pyiceberg's load_catalog() would merge
        # ~/.pyiceberg.yaml and PYICEBERG_* environment settings into the stored connection.
        return catalog_class(props.catalog_name, **config)


def resolve_iceberg_catalog_properties(properties: BaseModel | dict[str, Any]) -> IcebergCatalogProperties:
    raw = properties.model_dump(mode="python") if isinstance(properties, BaseModel) else properties
    return IcebergProperties.model_validate(raw).root


def build_iceberg_catalog_properties(properties: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
    """Translate stored connection payloads into pyiceberg catalog properties."""
    props = resolve_iceberg_catalog_properties(properties)
    credentials = IcebergSecrets.model_validate(secrets)
    if isinstance(props, IcebergRestCatalogProperties):
        config = _build_rest_catalog_properties(props, credentials)
    else:
        config = _build_sql_catalog_properties(props, credentials)
    config.update(_build_storage_properties(props.storage, credentials))
    return config


def _build_rest_catalog_properties(
    props: IcebergRestCatalogProperties,
    credentials: IcebergSecrets,
) -> dict[str, Any]:
    optional_values = {
        "warehouse": props.warehouse,
        "oauth2-server-uri": props.oauth2_server_uri,
        "scope": props.scope,
        "token": credentials.token,
        "credential": credentials.credential,
    }
    config: dict[str, Any] = {"uri": props.uri}
    config.update({key: value for key, value in optional_values.items() if value is not None})
    if not props.verify:
        config["ssl"] = {"cabundle": False}
    return config


def _build_sql_catalog_properties(
    props: IcebergSqlCatalogProperties,
    credentials: IcebergSecrets,
) -> dict[str, Any]:
    url = sa.URL.create(
        drivername=props.drivername,
        username=props.username,
        password=credentials.password,
        host=props.host,
        port=props.port,
        database=props.database,
    )
    config: dict[str, Any] = {
        "uri": url.render_as_string(hide_password=False),
        "init_catalog_tables": str(props.init_catalog_tables).lower(),
    }
    if props.warehouse is not None:
        config["warehouse"] = props.warehouse
    return config


def _build_storage_properties(
    storage: IcebergS3StorageProperties | None,
    credentials: IcebergSecrets,
) -> dict[str, str]:
    values = {
        "s3.access-key-id": credentials.s3_access_key_id,
        "s3.secret-access-key": credentials.s3_secret_access_key,
        "s3.session-token": credentials.s3_session_token,
    }
    if storage is not None:
        values["s3.endpoint"] = storage.endpoint_url
        values["s3.region"] = storage.region_name
    return {key: value for key, value in values.items() if value is not None}


def _resolve_catalog_class(catalog_type: str) -> type[Any]:
    try:
        if catalog_type == "sql":
            from pyiceberg.catalog.sql import SqlCatalog

            return SqlCatalog

        from pyiceberg.catalog.rest import RestCatalog
    except ImportError as exc:  # pragma: no cover
        raise InfrastructureError(
            "pyiceberg is required for Iceberg connections.",
            details={"catalog_type": catalog_type},
        ) from exc
    return RestCatalog
