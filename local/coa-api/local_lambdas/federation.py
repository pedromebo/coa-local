"""Local replacement for coa-dev-sources-federation-provisioner (JDBC sources only).

In AWS this step makes a JDBC source queryable through Athena: it creates a Glue
connection and federated catalog backed by an AWS-managed connector Lambda, then grants
Lake Formation SELECT to the serve runtime role. None of Glue federation, Athena
connectors or Lake Formation exists locally, and the local serve step queries the source
database directly (POSTGRESQL is one of COA's direct-query engines). So for JDBC sources
this step keeps the original's namespace check on the credential secret and then only
records ``queryable``. Every other sub-type goes to the original handler unchanged.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from coa_control_plane_server.models.source_sub_type import SourceSubType
from coa_sources.database.pipeline import federation_handler as original
from coa_sources.database.secret_binding import require_secret_namespace_binding

logger = logging.getLogger(__name__)


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    datasource_id = event["datasourceId"]
    source_id = event.get("sourceId") or datasource_id.removeprefix("DS#")
    namespace_id = event["namespaceId"]
    key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
    item = original._get_dao().get(key) or {}
    if item.get("sourceSubType") != SourceSubType.JDBC_DATABASE:
        return original.handler(event, context)

    raw = item.get("configuration", "{}")
    config = json.loads(raw) if isinstance(raw, str) else (raw or {})
    required = ("host", "port", "engine", "credentialSecretArn", "databaseName")
    if not all(config.get(k) for k in required):
        return {"provisioned": False, "reason": "incomplete-config"}

    # Same fail-closed check as the original: the secret must still be tagged for this namespace.
    require_secret_namespace_binding(config["credentialSecretArn"], namespace_id, datasource_id)
    original._get_dao().update(key=key, update_fields={"queryable": True}, condition="attribute_exists(PK)")
    logger.info("local_federation_direct_query", extra={"datasource_id": datasource_id, "engine": config["engine"]})
    return {"provisioned": False, "reason": "local-direct-query", "queryable": True}
