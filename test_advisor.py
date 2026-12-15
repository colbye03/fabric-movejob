import csv
import io
import json
import re
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from app import create_app
from assessment import DEMO, assess, workspace_id
from batch_inventory import export_batch
from fabric import FABRIC, POWER_BI, FabricClient, ServiceError
from model_operator import convert, redeploy


LOCAL = "http://127.0.0.1:8780"
SOURCE = DEMO["workspace"]["id"]
TARGET = "00000000-0000-4000-8000-000000000009"
MODEL = DEMO["items"][0]["id"]


class AdvisorTests(unittest.TestCase):
    def test_entra_pilot_isolates_simultaneous_workspace_lists(self):
        def fake_client(*, token):
            user = token(FABRIC)
            with self.assertRaises(ServiceError):
                token(POWER_BI)
            client = FabricClient(token=token)
            client.request = Mock(return_value=(200, {}, {"value": [
                {"id": SOURCE, "displayName": f"{user}-source", "capacityRegion": "Central US"},
                {"id": TARGET, "displayName": f"{user}-target"},
            ]}))
            return client

        def list_for(index):
            user = f"pilot-user-{index:02}"
            response = app.test_client().get("/fabric", headers={
                "X-MS-CLIENT-PRINCIPAL-ID": user, "X-MS-TOKEN-AAD-ACCESS-TOKEN": user})
            self.assertEqual(response.status_code, 200)
            markup = response.get_data(as_text=True)
            self.assertEqual(markup.count(f'<option value="{SOURCE}">{user}-source - Central US ({SOURCE})</option>'), 2)
            self.assertEqual(markup.count(f'<option value="{TARGET}">{user}-target - Region unavailable ({TARGET})</option>'), 2)
            self.assertNotIn(f"pilot-user-{(index + 1) % 10:02}-source", markup)

        with patch("fabric.FabricClient", side_effect=fake_client), ThreadPoolExecutor(max_workers=10) as pool:
            app = create_app(hosted=True, entra_live=True)
            anonymous = app.test_client()
            landing = anonymous.get("/").get_data(as_text=True)
            self.assertRegex(landing, r'<a\b[^>]*href="/fabric"[^>]*>Sign in with Microsoft Entra</a>')
            self.assertNotIn("Download demo runbook", landing)
            self.assertIn("/.auth/login/aad", anonymous.get("/fabric").location)
            self.assertEqual(anonymous.post("/", data={"mode": "delegated"}).status_code, 401)
            list(pool.map(list_for, range(10)))

    def test_entra_inventory_download_uses_only_delegated_fabric(self):
        inventory = {**DEMO, "destinationWorkspaceId": TARGET}
        with patch("fabric.FabricClient") as factory:
            client = create_app(hosted=True, entra_live=True).test_client()
            factory.return_value.inventory.return_value = inventory, []
            response = client.post("/", data={"mode": "delegated", "source": SOURCE, "destination": TARGET,
                                               "output": "inventory"}, headers={
                "X-MS-CLIENT-PRINCIPAL-ID": "fixture-user", "X-MS-TOKEN-AAD-ACCESS-TOKEN": "fixture-token"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.data), inventory)
            self.assertEqual(factory.call_args.kwargs["token"](FABRIC), "fixture-token")
            factory.return_value.inventory.assert_called_once_with(SOURCE, TARGET, power_bi_storage=False)

    def test_entra_results_group_eligible_and_review_first_and_offer_safe_snapshot(self):
        inventory = {**DEMO, "destinationWorkspaceId": TARGET}
        with patch("fabric.FabricClient") as factory:
            client = create_app(hosted=True, entra_live=True).test_client()
            factory.return_value.inventory.return_value = inventory, ["Fixture warning"]
            response = client.post("/", data={"mode": "delegated", "source": SOURCE, "destination": TARGET},
                                   headers={"X-MS-CLIENT-PRINCIPAL-ID": "private-user",
                                            "X-MS-TOKEN-AAD-ACCESS-TOKEN": "private-token"})
        self.assertEqual(response.status_code, 200)
        markup = response.get_data(as_text=True)
        expected = ["Eligible", "Review", "Blocked"]
        self.assertEqual(re.findall(r'<tbody data-status="([^"]+)"', markup), expected)
        self.assertEqual(re.findall(r'<span class="stat" data-status="([^"]+)"', markup), expected)
        self.assertIn("Large storage format (PremiumFiles)", markup)
        self.assertIn("Small storage format (Abf)", markup)
        self.assertIn('href="/fabric">Back to workspace selection', markup)
        self.assertIn('name="output" value="zip">Download workspace ZIP', markup)
        raw_log = re.search(r"data-log='([^']+)'", markup)[1]
        log = json.loads(raw_log)
        self.assertEqual(log["counts"], {"Blocked": 4, "Review": 1, "Eligible": 2})
        self.assertIn("Fixture warning", log["warnings"])
        for value in (SOURCE, TARGET, "private-user", "private-token"):
            self.assertNotIn(value, raw_log)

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
        row = assess({**DEMO, "items": [model]})["rows"][0]
        self.assertEqual(row["status"], "Review")
        self.assertIn("Conversion to Abf is not confirmed.", row["reason"])
        model["storageEvidence"] = {"target": "Abf"}
        row = assess({**DEMO, "items": [model]})["rows"][0]
        self.assertEqual(row["status"], "Review")
        self.assertIn("Storage format unverified.", row["reason"])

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
        staging = {"id": TARGET, "type": "Lakehouse", "displayName": "StagingLakehouseForDataflows_fixture"}
        inventory = {**DEMO, "items": [*DEMO["items"], staging], "checks": {"privateLink": True}}
        self.assertEqual(assess(inventory)["verdict"], "Blocked for reassignment")
        client = create_app().test_client()
        def download(output):
            return client.post("/", base_url=LOCAL, data={
                "output": output, "destination_region": "East US 2",
                "inventory": (io.BytesIO(json.dumps(inventory).encode()), "inventory.json")})

        response = download("runbook")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["Content-Disposition"].endswith(".md"))
        runbook = response.get_data(as_text=True)
        self.assertIn("Central US to East US 2", runbook)
        self.assertIn("### Blocking workspace checks\n\n- [ ] Check workspace Private Link", runbook)
        self.assertIn("- [ ] Run a test refresh", runbook)
        self.assertIn("- [ ] Do not copy managed staging", runbook)
        self.assertIn("## 4. Validate and cut over", runbook)
        self.assertIn("If validation fails, stop the cutover", runbook)
        self.assertIn("`actualStorage=Abf` after conversion", runbook)
        self.assertEqual(runbook.count("#### "), len(inventory["items"]))
        with zipfile.ZipFile(io.BytesIO(download("zip").data)) as archive:
            self.assertEqual(archive.read("workspace-runbook.md"), response.data)
            for guide in re.findall(r"\*\*In the ZIP:\*\* `([^`]+)`", runbook):
                self.assertIn(guide, archive.namelist())

    def test_public_hosted_app_allows_demo_but_never_uses_cli(self):
        client = create_app(hosted=True).test_client()
        response = client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"This site is public", response.data)
        with patch("fabric.FabricClient") as fabric:
            self.assertEqual(client.post("/", data={"mode": "live"}).status_code, 400)
            runbook_demo = client.post("/", data={"mode": "demo", "output": "runbook"})
            self.assertEqual(runbook_demo.status_code, 200)
            self.assertIn(b"Practice with this example", runbook_demo.data)
            self.assertIn(b"## 4. Validate and cut over", runbook_demo.data)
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
