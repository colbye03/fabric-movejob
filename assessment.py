import csv
import io
import json
import re
import zipfile
from pathlib import Path
from uuid import UUID
from urllib.parse import urlsplit


ALLOWED = {"report", "dashboard", "dataflowgen1", "paginatedreport", "datamart", "scorecard"}
BLOCKED = set("""notebook lakehouse warehouse dataflowgen2 datapipeline eventhouse eventstream
mirroreddatabase environment kqldatabase kqlqueryset kqldashboard sparkjobdefinition mlexperiment mlmodel
sqlendpoint mirroredwarehouse reflex graphqlapi mounteddatafactory sqldatabase copyjob variablelibrary
apacheairflowjob warehousesnapshot digitaltwinbuilder digitaltwinbuilderflow mirroredazuredatabrickscatalog
map anomalydetector userdatafunction graphmodel graphqueryset snowflakedatabase operationsagent cosmosdbdatabase
ontology eventschemaset dataagent mirroredcatalog policyset managedidentity appbackend orgapp orgappaudience
databuildtooljob azuredatabricksstorage plan monitoring deploymentplan sharesubscription share playbook
mirroredonelake postgresqldatabase customstreamconnector exploration""".split())
DOCS = "https://learn.microsoft.com/en-us/fabric/admin/portal-workspace-capacity-reassignment"
ROOT = Path(__file__).resolve().parent
CONTENT = json.loads((ROOT / "planner_content.json").read_text(encoding="utf-8"))


def key(value):
    return re.sub(r"[\s_-]+", "", value.casefold())


REGIONS = {key(name): (name, group["cloud"]) for group in CONTENT["regions"] for name in group["names"]}
MODEL = ("If conversion is approved, verify size and limits first; wait for actualStorage=Abf "
         "and retest refresh and queries. Otherwise redeploy a reviewed definition, reconnect "
         "or reload data, verify measures and security, and then rebind reports.")


def workspace_id(value):
    value = value.strip()
    if "://" in value:
        url = urlsplit(value)
        match = re.fullmatch(r"/groups/([0-9a-fA-F-]{36})(?:/list)?/?", url.path)
        if url.scheme != "https" or url.netloc not in {"app.fabric.microsoft.com", "app.powerbi.com"} or not match:
            raise ValueError("Use a Fabric or Power BI workspace URL or a workspace ID.")
        value = match[1]
    return identifier(value)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", value):
        raise ValueError("Expected a workspace or item UUID.")
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value.lower():
        raise ValueError("Expected a nonempty UUID in standard format.")
    return str(parsed)


DEMO = {
    "synthetic": True,
    "workspace": {"id": "00000000-0000-4000-8000-000000000001", "displayName": "Retail analytics (demo)"},
    "sourceRegion": "Central US", "destinationRegion": "West US 3",
    "inventoryComplete": True,
    "items": [
        {"id": "00000000-0000-4000-8000-000000000002", "type": "SemanticModel",
         "displayName": "Sales history", "storageEvidence": {"actual": "PremiumFiles"}},
        {"id": "00000000-0000-4000-8000-000000000003", "type": "DataflowGen2", "displayName": "Load orders"},
        {"id": "00000000-0000-4000-8000-000000000004", "type": "Report", "displayName": "Sales dashboard"},
        {"id": "00000000-0000-4000-8000-000000000005", "type": "Notebook", "displayName": "Daily enrichment"},
        {"id": "00000000-0000-4000-8000-000000000006", "type": "Lakehouse", "displayName": "Curated data"},
        {"id": "00000000-0000-4000-8000-000000000007", "type": "SemanticModel", "displayName": "Daily sales", "storageFormat": "Small"},
        {"id": "00000000-0000-4000-8000-000000000008", "type": "Dataflow", "displayName": "Unconfirmed generation"},
    ],
}


def assess(inventory, *, origin="Uploaded inventory", source_region="", destination_region="", destination_id=None):
    if not isinstance(inventory, dict) or not isinstance(inventory.get("workspace"), dict):
        raise ValueError("Inventory must contain a workspace object.")
    workspace = inventory["workspace"]
    source_id = identifier(workspace.get("id"))
    items = inventory.get("items")
    if not isinstance(items, list) or len(items) > 500:
        raise ValueError("Provide an items array with at most 500 entries.")
    source_region = source_region or inventory.get("sourceRegion") or ""
    destination_region = destination_region or inventory.get("destinationRegion") or ""
    if not all(isinstance(region, str) and len(region) <= 100 for region in (source_region, destination_region)):
        raise ValueError("Region must be text (up to 100 characters).")
    source_region, destination_region = source_region.strip(), destination_region.strip()
    source, destination = REGIONS.get(key(source_region)), REGIONS.get(key(destination_region))
    cross = bool(source and destination and source[1] == destination[1] == "public" and source[0] != destination[0])
    warnings, blockers = [], []
    if not cross:
        warnings.append("Same-region, sovereign, or unrecognized route: cross-region eligibility is not assessed.")
    for field in ("synthetic", "inventoryComplete"):
        if field in inventory and type(inventory[field]) is not bool:
            raise ValueError(f"{field} must be a boolean.")
    if inventory.get("inventoryComplete") and (inventory.get("continuationToken") or inventory.get("continuationUri")):
        raise ValueError("Merge all inventory pages before marking inventory complete.")
    if inventory.get("inventoryComplete") is not True:
        warnings.append("Inventory completeness is not confirmed.")
    checks = inventory.get("checks", {})
    if not isinstance(checks, dict):
        raise ValueError("checks must be an object.")
    for field, blocking, message in (
        ("destinationActive", False, "Confirm that the destination capacity is active."),
        ("permissionsVerified", False, "Confirm workspace and capacity permissions."),
        ("cmkCompatible", False, "Verify customer-managed key compatibility."),
        ("privateLink", True, "Check workspace Private Link with the networking owner."),
    ):
        if field in checks and type(checks[field]) is not bool:
            raise ValueError(f"{field} must be a boolean.")
        if checks.get(field) is blocking:
            blockers.append(message + " Supplied check blocks reassignment.")
        elif field not in checks:
            warnings.append(message)
    original_destination = inventory.get("destinationWorkspaceId")
    original_destination = identifier(original_destination) if original_destination else ""
    destination_id = original_destination if destination_id is None else identifier(destination_id) if destination_id else ""
    findings, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each item must be an object.")
        item_id = identifier(item.get("id"))
        if item_id in seen or ("workspaceId" in item and identifier(item["workspaceId"]) != source_id):
            raise ValueError("Inventory has a duplicate item ID or an item from another workspace.")
        seen.add(item_id)
        kind, name = item.get("type"), item.get("displayName")
        if not all(isinstance(field, str) and 0 < len(field.strip()) <= 256 for field in (kind, name)):
            raise ValueError("Each item needs a type and displayName.")
        item_type = key(kind)
        evidence = item.get("storageEvidence")
        if evidence is not None and not isinstance(evidence, dict):
            raise ValueError("storageEvidence must be an object.")
        state, reason, action = "Review", "No confirmed cross-region rule or subtype.", "Confirm the workload and dependencies."
        if item_type == "semanticmodel":
            formats = {"abf": "Abf", "small": "Abf", "smallstorageformat": "Abf",
                       "premiumfiles": "PremiumFiles", "large": "PremiumFiles", "largestorageformat": "PremiumFiles"}
            def storage(value):
                return formats.get(key(value)) if isinstance(value, str) else None
            actual = storage(item.get("storageFormat")) if evidence is None else storage(evidence.get("actual"))
            target = storage(evidence.get("target")) if evidence is not None else None
            provenance = "Supplied storage format" if evidence is None else "Actual storage"
            if actual is None or (evidence is not None and evidence.get("status", "Verified") != "Verified") or (target and target != actual):
                reason = "Actual storage unavailable or conversion not confirmed."
            elif actual == "PremiumFiles":
                state, reason = "Blocked", f"{provenance}: PremiumFiles. This is not a size measurement."
            else:
                state, reason = "Eligible", f"{provenance}: Abf (small format)."
            action = MODEL if state != "Eligible" else "Verify refresh, measures and report bindings after reassignment."
        elif item_type in ALLOWED:
            state, reason = "Eligible", "Item type is on Microsoft's cross-region allowlist."
        elif item_type in BLOCKED:
            state, reason = "Blocked", "Item type cannot move by cross-region reassignment."
            action = "Recreate or copy to a parallel workspace and verify dependencies before cutover."
            if name.casefold().startswith(("staginglakehousefordataflows", "stagingwarehousefordataflows")):
                action = "Verify managed staging; rebuild the flows and business outputs, not the staging item."
            elif item_type == "dataflowgen2":
                action = "Remap a reviewed definition, refresh into an isolated output, and reconcile schema, counts and key totals."
        elif item_type == "dataflow":
            reason = "Generic Dataflow type does not establish Gen1 or Gen2."
            action = "Confirm the generation in Fabric. Only confirmed Dataflow Gen2 gets a Dataflow migration script."
        mapped = item.get("destinationItemId")
        if mapped is not None and not original_destination:
            raise ValueError("destinationItemId requires an inventory destinationWorkspaceId.")
        definition = item.get("definitionEvidence", {})
        if not isinstance(definition, dict):
            raise ValueError("definitionEvidence must be an object.")
        definition_note = "Not collected."
        if definition.get("status") == "Exported" and type(definition.get("partCount")) is int and definition["partCount"] > 0:
            definition_note = f"Exported locally ({definition['partCount']} parts); payload not included."
        elif definition.get("status") in ("Skipped", "Unavailable") and isinstance(definition.get("reason"), str):
            definition_note = f"{definition['status']}: {definition['reason'][:500]}"
        elif definition:
            raise ValueError("Invalid definitionEvidence.")
        findings.append(dict(id=item_id, name=name, kind=kind, status=state if cross else "Review",
                             definition=definition_note, item_type=item_type,
                             mapped=identifier(mapped) if mapped is not None and destination_id == original_destination else "",
                             parent=identifier(item["parentLakehouseId"]) if "parentLakehouseId" in item else "",
                             reason=reason, action=action if cross else "Verify the capacity route before applying cross-region guidance."))
    counts = {status: sum(row["status"] == status for row in findings) for status in ("Blocked", "Review", "Eligible")}
    if any(row["item_type"] in ("dataflow", "dataflowgen2") for row in findings):
        warnings.append("Check for hidden Dataflow Gen2 staging lakehouses and warehouses.")
    verdict = ("Blocked for reassignment" if counts["Blocked"] or blockers else "Needs verification"
               if counts["Review"] or warnings or not cross
               else "Candidate for reassignment")
    findings.sort(key=lambda row: {"Blocked": 0, "Review": 1, "Eligible": 2}[row["status"]])
    by_id = {row["id"]: row for row in findings}
    for row in findings:
        parent = by_id.get(row["parent"]) if row["item_type"] == "sqlendpoint" else None
        row["parent"] = parent["id"] if parent and parent["item_type"] == "lakehouse" else ""
        row["managed"] = bool(staging(row) or (row["parent"] and staging(parent)))
        row["helpers"] = helper_names(row)
    name = workspace.get("displayName") or "Workspace"
    if not isinstance(name, str) or len(name) > 256:
        raise ValueError("Workspace displayName must be text (up to 256 characters).")
    return dict(name=name, id=source_id, source=source[0] if source else source_region,
                destination=destination[0] if destination else destination_region, origin=origin,
                synthetic=inventory.get("synthetic") is True, destination_id=destination_id, blockers=blockers,
                warnings=warnings, verdict=verdict, rows=findings, counts=counts)


def safe(value):
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>~&])", r"\\\1", " ".join(value.split()))


def runbook(result):
    notes = [f"# {safe(result['name'])}", result["verdict"],
             f"Evidence: {result['origin']}. Route: {safe(result['source'])} -> {safe(result['destination'])}.",
             f"Source workspace: `{result['id']}`. Destination: `{result['destination_id'] or 'not supplied'}`.",
             "Synthetic demo. Do not use these IDs against a tenant." if result["synthetic"] else
             "Inventory and capacity findings are not authorization to migrate.",
             *result["blockers"], *result["warnings"], DOCS]
    for row in result["rows"]:
        notes.append(f"- {safe(row['name'])} (`{row['id']}`): {row['status']}. {row['reason']} {row['action']}")
        notes.append(f"  Definition: {safe(row['definition'])}")
    notes.append("Keep the source running until sign-off. Do not copy managed staging or overwrite existing items.")
    return "\n\n".join(notes) + "\n"


def mapping_csv(result, rows):
    mapping = io.StringIO(newline="")
    writer = csv.writer(mapping)
    writer.writerow(["source_workspace_id", "source_item_id", "destination_workspace_id", "destination_item_id",
                     "dependency_owner", "verification"])
    for row in rows:
        writer.writerow([result["id"], row["id"], result["destination_id"], row["mapped"], "",
                         "Supplied; verify in Fabric" if row["mapped"] else ""])
    return mapping.getvalue()


def download_stem(name, item_id, fallback):
    slug = re.sub(r"[\W_]+", "-", name.casefold()).strip("-")[:40].rstrip("-") or fallback
    return f"{slug}-{item_id}"


def staging(row):
    return (row["item_type"] in ("lakehouse", "warehouse", "sqlendpoint") and
            re.match(r"^staging(?:lakehouse|warehouse)fordataflows(?:_|$)", row["name"], re.I))


def helper_names(row):
    kind = row["item_type"]
    if row["managed"]:
        return []
    return {
        "notebook": ["NotebookMigration.ps1"],
        "dataflowgen2": ["DataflowMigration.ps1", "validate-output.sql"],
        "lakehouse": ["LakehouseCopy.py", "validate-output.sql"],
        "warehouse": ["validate-output.sql"],
        "sqlendpoint": ["validate-output.sql"],
        "kqldatabase": ["validate-output.kql"],
    }.get(kind, [])


def handoff(result):
    assets = ROOT / "operator-assets"
    by_id = {row["id"]: row for row in result["rows"]}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.md", "# Fabric Move Advisor handoff\n\nStart with [workspace-runbook.md](workspace-runbook.md). "
                         "Use the root dependency-map.csv as the master mapping. Review item guides before running scripts locally. "
                         "Definition payloads, business data, credentials and permissions are not included.\n")
        archive.writestr("workspace-runbook.md", runbook(result))
        archive.writestr("dependency-map.csv", mapping_csv(result, result["rows"]))
        for row in result["rows"]:
            folder = "items/" + download_stem(row["name"], row["id"], "item")
            kind = row["item_type"]
            parent = by_id.get(row["parent"])
            managed = row["managed"]
            helpers = row["helpers"]
            guide = CONTENT["guides"].get(kind, {})
            steps = guide.get("steps", "Confirm a supported export or rebuild method with the workload owner.")
            if managed:
                steps = ("Do not copy managed staging. Rebuild the Dataflow Gen2 and its business outputs first. "
                         "Let Fabric create staging and validate the flow against isolated test inputs and outputs.")
            elif kind == "semanticmodel":
                steps += "\n\n" + MODEL
            evidence = f"\n\nParent Lakehouse (inventory endpoint mapping): {safe(parent['name'])} (`{parent['id']}`)." if parent else ""
            extra = guide.get("extra", "") if not managed else ""
            archive.writestr(f"{folder}/README.md",
                             f"# {safe(row['name'])}\n\n{'Synthetic demo; do not use these IDs against a tenant. ' if result['synthetic'] else ''}"
                             f"{safe(row['kind'])} `{row['id']}` | Source `{result['id']}`\n\n"
                             f"{row['status']}: {row['reason']}\n\n{row['action']}\n\nDefinition: {safe(row['definition'])}"
                             f"{evidence}\n\n## Migration and validation\n\n{steps}\n\n"
                             f"Keep the source and capacity running. If validation fails, restore consumer bindings and reconcile writes.\n{extra}\n{DOCS}\n")
            archive.writestr(f"{folder}/dependency-map.csv", mapping_csv(result, [row, parent] if parent else [row]))
            if "NotebookMigration.ps1" in helpers or "DataflowMigration.ps1" in helpers:
                base, script, item_type = (("notebook", "NotebookMigration.ps1", "Notebook") if kind == "notebook"
                                           else ("dataflow", "DataflowMigration.ps1", "DataflowGen2"))
                archive.writestr(f"{folder}/{script}", (assets / "NotebookMigration.ps1").read_bytes())
                archive.writestr(f"{folder}/{base}-source.json", json.dumps({
                    "synthetic": result["synthetic"], "type": item_type,
                    "sourceWorkspaceId": result["id"], "itemId": row["id"],
                }, indent=2))
            if "LakehouseCopy.py" in helpers:
                archive.writestr(f"{folder}/LakehouseCopy.py", (assets / "LakehouseCopy.py").read_bytes())
                archive.writestr(f"{folder}/lakehouse-copy.json", json.dumps({
                    "synthetic": result["synthetic"], "sourceWorkspaceId": result["id"], "sourceLakehouseId": row["id"],
                    "destinationWorkspaceId": result["destination_id"], "destinationLakehouseId": row["mapped"], "tables": [],
                }, indent=2))
            if "validate-output.sql" in helpers:
                archive.writestr(f"{folder}/validate-output.sql", CONTENT["sql"])
            if "validate-output.kql" in helpers:
                archive.writestr(f"{folder}/validate-output.kql", CONTENT["kql"])
    output.seek(0)
    return output
