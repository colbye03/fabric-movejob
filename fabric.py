import json
import shutil
import subprocess
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from assessment import identifier


FABRIC = "https://api.fabric.microsoft.com"
POWER_BI = "https://analysis.windows.net/powerbi/api"


class ServiceError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class AzureCli:
    def __init__(self):
        self.tokens = {}

    def __call__(self, audience):
        if audience not in self.tokens:
            az = shutil.which("az") or shutil.which("az.cmd")
            if not az:
                raise ServiceError("Azure CLI was not found. Install it and run az login first.")
            args = [az, "account", "get-access-token", "--resource", audience, "--query", "accessToken", "-o", "tsv"]
            try:
                result = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise ServiceError("Could not run Azure CLI token acquisition.") from error
            if result.returncode or not result.stdout.strip():
                raise ServiceError("Could not acquire an Azure CLI token. Check az login and tenant access.")
            self.tokens[audience] = result.stdout.strip()
        return self.tokens[audience]


class FabricClient:
    def __init__(self, token=None):
        self.token = token or AzureCli()
        self.transport = build_opener(NoRedirect())

    def request(self, path, *, power_bi=False, method="GET", body=None):
        host, audience = ("https://api.powerbi.com/v1.0/myorg", POWER_BI) if power_bi else (FABRIC + "/v1", FABRIC)
        request = Request(host + "/" + path, method=method,
                          data=None if body is None else json.dumps(body).encode(),
                          headers={"Authorization": "Bearer " + self.token(audience),
                                   "Content-Type": "application/json"})
        try:
            with self.transport.open(request, timeout=15) as response:
                data = response.read(8 * 1024 * 1024 + 1)
                if len(data) > 8 * 1024 * 1024:
                    raise ServiceError("Service response exceeded the size limit.")
                payload = json.loads(data) if data else {}
                if not isinstance(payload, dict):
                    raise ServiceError("Unexpected service response.")
                return response.status, response.headers, payload
        except HTTPError as error:
            error.close()
            raise ServiceError(f"Microsoft service returned HTTP {error.code}.") from error
        except (URLError, TimeoutError, ValueError) as error:
            raise ServiceError("Microsoft service request failed or returned invalid JSON.") from error

    def pages(self, path):
        seen = set()
        token = None
        for _ in range(25):
            separator = "&" if "?" in path else "?"
            query = path + ((separator + urlencode({"continuationToken": token})) if token else "")
            data = self.request(query)[2]
            if not isinstance(data.get("value"), list):
                raise ServiceError("Invalid Fabric list response.")
            yield from data["value"]
            token = data.get("continuationToken")
            if not token:
                if data.get("continuationUri"):
                    raise ServiceError("Fabric omitted the pagination token; inventory is incomplete.")
                return
            if not isinstance(token, str) or token in seen:
                raise ServiceError("Fabric returned an invalid or repeated pagination token.")
            seen.add(token)
        raise ServiceError("Fabric pagination limit reached; inventory is incomplete.")

    def model(self, workspace, item):
        path = f"groups/{identifier(workspace)}/datasets/{identifier(item)}"
        data = self.request(path + "?%24expand=actualStorage", power_bi=True)[2]
        actual = data.get("actualStorage") or {}
        if str(data.get("id", "")).lower() != item or str(actual.get("id", actual.get("Id", ""))).lower() != item:
            raise ServiceError("Actual storage was unavailable or did not match the model ID.")
        return dict(actual=actual.get("storageMode"), target=data.get("targetStorageMode"))

    def workspaces(self):
        return [(identifier(item["id"]), item["displayName"], item.get("capacityRegion"))
                for item in self.pages("workspaces")]

    def inventory(self, source, destination, *, power_bi_storage=True):
        workspace = self.request(f"workspaces/{source}")[2]
        target = self.request(f"workspaces/{destination}")[2]
        capacities = {capacity["id"]: capacity for capacity in self.pages("capacities")}
        source_capacity = capacities.get(workspace.get("capacityId"), {})
        target_capacity = capacities.get(target.get("capacityId"), {})
        warnings = []
        if target_capacity.get("state") != "Active":
            warnings.append("Destination capacity is not active or not visible to this identity.")
        if not power_bi_storage:
            warnings.append("This sign-in reads Fabric inventory only. Semantic model storage requires separate Power BI access.")
        items = []
        for item in self.pages(f"workspaces/{source}/items?recursive=true"):
            if len(items) == 500:
                raise ServiceError("Workspace exceeded the 500-item pilot limit.")
            if power_bi_storage and item.get("type") == "SemanticModel":
                try:
                    item["storageEvidence"] = self.model(source, identifier(item["id"]))
                except ServiceError as error:
                    warnings.append(f"{item.get('displayName', 'Model')}: {error}")
            fields = ("id", "displayName", "type", "workspaceId", "storageEvidence")
            items.append({field: item[field] for field in fields if field in item})
        return dict(workspace={field: workspace.get(field) for field in ("id", "displayName")},
                    items=items, sourceRegion=source_capacity.get("region") or "",
                    destinationWorkspaceId=destination,
                    destinationRegion=target_capacity.get("region") or "", inventoryComplete=False), warnings
