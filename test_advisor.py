import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from app import create_app
from assessment import DEMO, assess, workspace_id
from batch_inventory import export_batch
from fabric import FabricClient, ServiceError
from model_operator import convert, redeploy


LOCAL = "http://127.0.0.1:8780"
SOURCE = DEMO["workspace"]["id"]
TARGET = "00000000-0000-4000-8000-000000000009"
MODEL = DEMO["items"][0]["id"]


class AdvisorTests(unittest.TestCase):
    def test_batch_keeps_successes_after_failure_and_handles_duplicate_urls(self):
        second = "00000000-0000-4000-8000-000000000010"
        failed = "00000000-0000-4000-8000-000000000011"
        client = Mock()
        def inventory(source, destination):
            if source == failed:
                raise ServiceError("Microsoft service returned HTTP 403.")
            return {**DEMO, "workspace": {"id": source, "displayName": "Same name"},
                    "destinationWorkspaceId": destination}, ["Fixture warning"]

        client.inventory.side_effect = inventory
        url = f"https://app.fabric.microsoft.com/groups/{SOURCE}/list"
        with tempfile.TemporaryDirectory() as working:
            output = Path(working) / "new"
            results = export_batch(client, [url, failed, SOURCE, second], TARGET, output)
            self.assertEqual([r["status"] for r in results], ["Exported", "Failed", "Skipped", "Exported"])
            self.assertEqual(client.inventory.call_count, 3)
            self.assertEqual(json.loads((output / "batch-summary.json").read_text(encoding="utf-8")), results)
            for entry in (results[0], results[-1]):
                blob = json.loads((output / entry["inventory"]).read_text(encoding="utf-8"))
                self.assertEqual(blob["workspace"]["id"], entry["workspaceId"])
                with zipfile.ZipFile(output / entry["handoff"]) as archive:
                    self.assertIsNone(archive.testzip())
                    self.assertIn(b"Fixture warning", archive.read("workspace-runbook.md"))
            with self.assertRaises(FileExistsError):
                export_batch(client, [SOURCE], TARGET, output)

    def test_generic_dataflow_explains_missing_script_and_confirmed_item_gets_it(self):
        client = create_app().test_client()
        def upload(output, kind):
            inventory = {**DEMO, "items": [{**DEMO["items"][1], "type": kind}]}
            return client.post("/", base_url=LOCAL, data={"output": output,
                "inventory": (io.BytesIO(json.dumps(inventory).encode()), "inventory.json")})

        self.assertIn(b"Only confirmed Dataflow Gen2", upload("", "Dataflow").data)
        self.assertIn(b"DataflowMigration.ps1", upload("", "DataflowGen2").data)
        for kind in ("Dataflow", "DataflowGen2"):
            with zipfile.ZipFile(io.BytesIO(upload("zip", kind).data)) as archive:
                self.assertEqual(any(n.endswith("/DataflowMigration.ps1") for n in archive.namelist()),
                                 kind == "DataflowGen2")

    def test_move_classification_and_unverified_conversion(self):
        result = assess(DEMO)
        self.assertEqual(result["counts"], {"Blocked": 4, "Review": 1, "Eligible": 2})
        model = {**DEMO["items"][0], "storageEvidence": {"actual": "PremiumFiles", "target": "Abf"}}
        self.assertEqual(assess({**DEMO, "items": [model]})["rows"][0]["status"], "Review")

    def test_upload_and_extract_full_handoff(self):
        extra = {"id": TARGET, "type": "Lakehouse", "displayName": "StagingLakehouseForDataflows_fixture"}
        inventory = {**DEMO, "items": [*DEMO["items"], extra]}
        response = create_app().test_client().post(
            "/", base_url=LOCAL, data={"mode": "upload", "output": "zip",
                                       "inventory": (io.BytesIO(json.dumps(inventory).encode()), "inventory.json")})
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn(b"PremiumFiles", archive.read("workspace-runbook.md"))
            names = archive.namelist()
            for helper in ("NotebookMigration.ps1", "DataflowMigration.ps1", "LakehouseCopy.py", "validate-output.sql"):
                self.assertTrue(any(name.endswith("/" + helper) for name in names))
            self.assertFalse(any("staginglakehouse" in name and name.endswith(".py") for name in names))
            manifest = next(name for name in names if name.endswith("/notebook-source.json"))
            self.assertIs(json.loads(archive.read(manifest))["synthetic"], True)
            self.assertFalse(any(name.endswith(".definition.json") for name in names))

    def test_destination_override_drops_old_mapping_and_region_alias_resolves(self):
        inventory = {**DEMO, "destinationWorkspaceId": TARGET,
                     "items": [{**DEMO["items"][0], "destinationItemId": MODEL}]}
        self.assertEqual(assess(inventory)["rows"][0]["mapped"], MODEL)
        moved = assess(inventory, destination_id=SOURCE, source_region="centralus")
        self.assertEqual(moved["source"], "Central US")
        self.assertEqual(moved["rows"][0]["mapped"], "")
        self.assertEqual(assess(inventory, destination_region="US Gov Virginia")["rows"][0]["status"], "Review")

    def test_workspace_checks_and_standalone_runbook(self):
        inventory = {**DEMO, "items": [DEMO["items"][2]], "checks": {"privateLink": True}}
        self.assertEqual(assess(inventory)["verdict"], "Blocked for reassignment")
        client = create_app().test_client()
        response = client.post("/", base_url=LOCAL, data={"output": "runbook", "destination_region": "East US 2"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"East US 2", response.data)
        self.assertTrue(response.headers["Content-Disposition"].endswith(".md"))

    def test_public_hosted_app_allows_demo_but_never_uses_cli(self):
        client = create_app(hosted=True).test_client()
        response = client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"This site is public", response.data)
        with patch("fabric.FabricClient") as fabric:
            self.assertEqual(client.post("/", data={"mode": "live"}).status_code, 400)
            fabric.assert_not_called()
        self.assertEqual(client.post("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

    def test_workspace_url_and_pagination(self):
        self.assertEqual(workspace_id(f"https://app.fabric.microsoft.com/groups/{SOURCE}/list"), SOURCE)
        with self.assertRaises(ValueError):
            workspace_id(f"https://other.example/groups/{SOURCE}")
        client = FabricClient(token=lambda audience: "fixture")
        client.request = Mock(side_effect=[
            (200, {}, {"value": [1], "continuationToken": "a&b"}),
            (200, {}, {"value": [2]}),
        ])
        self.assertEqual(list(client.pages("items?recursive=true")), [1, 2])
        client.request.assert_called_with("items?recursive=true&continuationToken=a%26b")

    def test_conversion_requires_actual_storage_and_never_mistakes_patch_for_success(self):
        client = Mock()
        client.model.return_value = {"actual": "PremiumFiles", "target": "PremiumFiles"}
        self.assertIn("Preview", convert(client, SOURCE, MODEL)["status"])
        client.request.assert_not_called()
        with self.assertRaisesRegex(ServiceError, "unconfirmed"):
            convert(client, SOURCE, MODEL, apply=True, timeout=0)
        client.request.assert_called_once_with(f"groups/{SOURCE}/datasets/{MODEL}", power_bi=True,
                                               method="PATCH", body={"targetStorageMode": "Abf"})

    def test_model_redeploy_preview_and_destination_only(self):
        client = Mock()
        definition = {"parts": [{"path": "model.bim", "payload": "e30=", "payloadType": "InlineBase64"},
                                {"path": ".platform", "payload": "e30=", "payloadType": "InlineBase64"}]}
        self.assertEqual(redeploy(client, SOURCE, TARGET, "Fixture", definition)["parts"], 1)
        client.request.assert_not_called()
        client.request.return_value = 201, {}, {"type": "SemanticModel", "workspaceId": TARGET, "id": MODEL}
        self.assertEqual(redeploy(client, SOURCE, TARGET, "Fixture", definition, apply=True)["id"], MODEL)
        client.request.assert_called_once_with(
            f"workspaces/{TARGET}/semanticModels", method="POST",
            body={"displayName": "Fixture", "definition": {"parts": definition["parts"][:1]}})


if __name__ == "__main__":
    unittest.main()
