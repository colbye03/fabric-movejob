# Fabric Move Advisor

**Know what blocks a Fabric workspace move before you touch the source.**

Fabric Move Advisor is a Python/Flask planner for cross-region Microsoft Fabric migrations. Give it a workspace inventory and a destination region. It explains which items are eligible for capacity reassignment, which ones block the move, and which need more evidence. Then it builds a single handoff ZIP with a workspace runbook, dependency map, and an item folder for every workload.

> **This is a preflight and handoff tool, not a migration engine.** An eligible item is not proof that the workspace can move. The web app never reassigns capacities, runs workloads, or deletes source items.

## Try it in two minutes

```powershell
python -m pip install -r .\requirements.txt
python .\app.py
```

Open <http://127.0.0.1:8780>. Try the synthetic demo or upload MoveCheck inventory JSON. Select the regions, optionally supply a destination workspace ID, and download a Markdown runbook or a ZIP with a master mapping, per-item guides, the existing Notebook/Dataflow PowerShell and Lakehouse Python helpers, and applicable SQL/KQL verification. The scripts run only on the operator's side. No definition payloads or credentials are included. Uploaded metadata is processed by Python on the app server, not entirely in the browser. There is no database or application-level retention.

1. **Start with the demo.** It includes a report, small- and large-format semantic models, a Notebook, a Lakehouse, a confirmed Dataflow Gen2, and a Dataflow whose generation is unknown.
2. **Compare two regions.** Read the evidence next to each finding. A `PremiumFiles` model blocks in-place cross-region reassignment; that value is a storage format, not a size measurement. A generic `Dataflow` stays under review until its generation is confirmed. Use **Download demo runbook** to see a complete example without signing in or uploading anything.
3. **Download workspace ZIP** and open `workspace-runbook.md`. It walks through the verdict, preflight checks, per-item migration steps, validation, cutover, and rollback with Markdown checkboxes. The root `dependency-map.csv` tracks source and destination IDs. Each `items/<name>-<id>/` folder has its own guide and applicable helpers. **Download runbook** gives you the same checklist without scripts or guides.

| Workload | What the ZIP gives you | What still needs validation |
|---|---|---|
| Notebook | PowerShell definition export and guarded destination creation; verifies cell text, type, and order | Runtime, libraries, permissions, and remapped dependencies |
| Confirmed Dataflow Gen2 | PowerShell definition export, schedule capture where readable, reviewed destination creation, and output SQL | Connections, credentials, publish/refresh, and real sink outputs |
| Business Lakehouse | Preview-first PySpark copy for selected Delta snapshots, plus SQL checks | Large-scale runs, Files, shortcuts, table history, and business reconciliation |
| Managed Dataflow staging | Guide only; do not copy it as an independent workload | Rebuild the parent flow and verify its business outputs |
| Semantic model | Storage evidence and a conversion or redeployment plan | Fit in small storage, data refresh, measures, report bindings, and security |

## Bring your own inventory

For local live assessment, sign in with `az login` and start `python .\app.py --local-live`. Paste the source and destination workspace URLs or IDs. The app reads available Fabric capacity metadata and recursive item pages plus Power BI `actualStorage`. It cannot verify hidden artifacts, organizational controls, or actual model size. It stays conservative if evidence is missing or a storage conversion is pending.

The assessment's **In the ZIP** column shows each item's scripts or validation queries. Select **Download workspace ZIP**, not **Download runbook**, to get them. If Fabric lists a flow as `Dataflow`, verify its generation independently and set `type` to `DataflowGen2` in the inventory only if confirmed. A generic Dataflow gets a guide, not the Gen2 helper.

### Export one or more workspaces locally

Run `az login`, then pass up to 25 source workspace URLs or IDs and one shared destination. To paste a longer list, use `--source-file` with a plain text file containing one workspace URL or ID per line.

```powershell
python .\batch_inventory.py '<source-workspace-url>' '<another-source-id>' `
  --destination '<destination-workspace-url>' `
  --output "$HOME\MoveAdvisor-exports"
```

Use a **new directory outside the repo**. Each successful workspace gets its own uploadable inventory JSON and full migration ZIP. `batch-summary.json` records verdicts, counts, warnings, and errors. Invalid or inaccessible sources do not stop the rest of the batch; duplicate IDs are skipped. The command exits nonzero if any entry fails, even when other exports succeed. Use separate batches for different destinations. This is read-only and does not infer a generic Dataflow's subtype from its name or prove the inventory includes hidden staging.

For manual or offline assessment, **Sample inventory JSON** shows the file format. The web upload still accepts one workspace file at a time. Keep real inventory metadata local, and use only synthetic or sanitized examples on a public deployment.

## How it works

| File | Responsibility |
|---|---|
| [app.py](app.py) | Flask HTTP routes, upload handling, rendering, and downloads |
| [assessment.py](assessment.py) | Inventory validation, reassignment rules, runbook, and ZIP generation |
| [planner_content.json](planner_content.json) | Region catalog, workload playbooks, and SQL/KQL templates |
| [templates/index.html](templates/index.html) | Server-rendered browser UI |
| [fabric.py](fabric.py) | Local Azure CLI-backed metadata reads; excluded from the Azure build |
| [batch_inventory.py](batch_inventory.py) | Local batch assessment, inventory exports, and per-workspace handoff ZIPs |
| [model_operator.py](model_operator.py) | Local-only, preview-first semantic-model conversion and redeployment |
| [operator-assets](operator-assets) | Downloadable migration helpers; never executed by the server |
| [build_pilot.py](build_pilot.py) | Explicit allowlist for the Azure deployment ZIP |

The decision rules follow Microsoft's [workspace capacity reassignment guidance](https://learn.microsoft.com/en-us/fabric/admin/portal-workspace-capacity-reassignment). Unknowns stay visible rather than being treated as approvals. Keep the source active until the destination's data, workload behavior, and access are verified.

## Authorized model operator commands

These are CLI-only and excluded from the hosted package. Both default to preview. `PremiumFiles` is a storage mode, not a byte count. To estimate imported model size before considering conversion, use [XMLA/SSMS model properties or storage DMVs](https://learn.microsoft.com/en-us/fabric/enterprise/powerbi/service-premium-large-models#checking-semantic-model-size), compare against applicable limits, and confirm the model can refresh in small format. An estimate is not proof of fit.

For a manual size check, connect SSMS to the authorized workspace's XMLA endpoint and select the specific model. Verify the workspace and model IDs, then record the model properties estimate or sum `DICTIONARY_SIZE` and segment `USED_SIZE` using Microsoft's documented storage queries. Record the timestamp and method along with the estimate. Do not treat an empty result or an access error as zero bytes. For DirectQuery or Direct Lake, this is not a measurement of the underlying source or OneLake data. Keep this estimate separate from `actualStorage` and from the reassignment verdict.

```powershell
python .\model_operator.py convert-small '<workspace>' '<model-id>'
python .\model_operator.py redeploy '<source>' '<destination>' 'New model name' '.\reviewed.definition.json'
```

- **Conversion:** Only after testing on a disposable model and confirming owner approval and fit, add `--apply --owner-confirmed-fit`. This is a source model change. The script waits for actual `Abf`; it does not refresh, verify performance, or reassign workspaces. Other Fabric items can still block reassignment.
- **Redeployment:** Export via a supported Fabric definition API or authoring tool. Review the definition privately and remap all connections, partitions, and item references. Add `--apply --reviewed-bindings` only for an approved new model. The script creates only in the distinct destination. Verify storage format on the target, connect/refresh the model, test measures and RLS under representative identities, then rebind reports. The definition does not carry imported data or credentials. If creation is ambiguous, inspect Fabric before retrying.
- **Dataflow pilot acceptance:** Deploy a reviewed synthetic definition, remap to a known synthetic input and isolated output, publish and run a test refresh, then compare schema, exact row values or key totals, and destination bindings. Leave schedules off. An exact mashup and equivalent metadata are not evidence of refresh success.

## Public Azure pilot

Use an approved Linux Python Azure App Service with HTTPS-only. This pilot is publicly accessible without sign-in, so use only synthetic or sanitized inventories, never confidential workspace metadata. The deployment ZIP includes generic downloadable helpers but not the live Fabric client, model operator commands, tenant configuration, or credentials.

Build the web-only package:

```powershell
python .\build_pilot.py .\fabric-move-advisor.zip
```

Enable `SCM_DO_BUILD_DURING_DEPLOYMENT=true` for ZIP build automation and set the startup command to `python app.py --app-service`. Deploy the allowlisted ZIP to the approved app. Verify that visitors without cookies can load the demo and download a handoff ZIP, and that live mode is rejected. Hosted mode supports demo and inventory upload only; per-user delegated Fabric and Power BI access requires separate app registration and consent.

### Optional Entra-connected pilot

Use a **separate** App Service to preserve the public demo. Build its package with `python .\build_pilot.py .\entra-pilot.zip --entra-pilot`. Configure App Service Authentication to allow anonymous requests, enable the Microsoft Entra provider with a single-tenant registration and the token store, and request only the Fabric delegated scopes `Workspace.Read.All` and `Capacity.Read.All`. Follow tenant consent rules; don't grant application permissions. Enable HTTPS and set `MOVEADVISOR_ENTRA_LIVE=1` only after verifying that App Service authenticates users and injects its protected identity headers. Never expose the Python listener directly or enable this mode behind a proxy that forwards client-supplied identity headers.

Visitors can try the demo without signing in. Select **Sign in with Microsoft Entra** at the top of the page to list workspaces using your App Service session. The source and destination dropdowns show the capacity region next to each workspace name, or **Region unavailable** if Fabric does not return one. Select a source and destination, then assess or download the inventory and handoff. The Flask app uses a fresh client per request, never stores tokens in app code, and does not fall back to a shared identity. This pilot requests a Fabric token only; model storage verification through Power BI is separate and stays unconfirmed. Keep exported inventories private.

The results page lists **Eligible**, then **Needs review**, then **Not eligible**. Model evidence identifies **Small storage format (Abf)** or **Large storage format (PremiumFiles)** when known, not model size in bytes. Select **Back to workspace selection** to assess another route. **Download assessment log** saves a JSON snapshot of the assessment time, regions, verdict, counts, blockers and warnings. It does not include credentials, user identifiers, workspace IDs, or raw authentication logs.

## Verify

```powershell
python -B -m unittest -v
```

The tests cover upload and ZIP extraction, hosted route gating, pagination, model conversion verification, and destination-only redeployment with mocked APIs.
