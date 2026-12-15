import argparse
import json
import time
from pathlib import Path

from assessment import identifier, workspace_id
from fabric import FabricClient, ServiceError


def convert(client, workspace, item, *, apply=False, timeout=180, pause=time.sleep):
    observed = client.model(workspace, item)
    if not apply:
        return {"before": observed, "requested": "Abf", "status": "Preview; no change made"}
    if observed["actual"] == "Abf" and observed["target"] in (None, "Abf"):
        return {"status": "Already Abf", "after": observed}
    if observed["actual"] != "PremiumFiles" or observed["target"] not in (None, "PremiumFiles"):
        raise ServiceError("Current storage is unknown or a conversion is already pending.")
    client.request(f"groups/{workspace}/datasets/{item}", power_bi=True, method="PATCH",
                   body={"targetStorageMode": "Abf"})
    deadline = time.monotonic() + timeout
    while True:
        actual = client.model(workspace, item)
        if actual["actual"] == "Abf" and actual["target"] in (None, "Abf"):
            return {"status": "Storage converted; refresh and validation still required", "after": actual}
        if time.monotonic() + 5 > deadline:
            raise ServiceError("Conversion was requested but actual Abf storage is unconfirmed. Check Power BI before retrying.")
        pause(5)


def redeploy(client, source, destination, name, definition, *, apply=False, pause=time.sleep):
    if source == destination or not name.strip() or len(name) > 256:
        raise ValueError("Specify a distinct destination and a valid new model name.")
    parts = definition.get("parts") if isinstance(definition, dict) else None
    if not isinstance(parts, list) or not parts or not all(isinstance(part, dict) for part in parts):
        raise ValueError("Use a reviewed Fabric semantic model definition with parts.")
    parts = [part for part in parts if part.get("path") != ".platform"]
    if not parts or any(not part.get("path") or not part.get("payload") or part.get("payloadType") != "InlineBase64" for part in parts):
        raise ValueError("The reviewed definition must contain nonempty InlineBase64 model parts.")
    if not apply:
        return {"status": "Preview; no change made", "destination": destination, "name": name, "parts": len(parts)}
    target_definition = {"parts": parts}
    if definition.get("format"):
        target_definition["format"] = definition["format"]
    status, headers, result = client.request(f"workspaces/{destination}/semanticModels", method="POST",
                                              body={"displayName": name, "definition": target_definition})
    if status == 202:
        operation = identifier(headers.get("x-ms-operation-id"))
        deadline = time.monotonic() + 240
        while True:
            retry = headers.get("Retry-After", "5")
            delay = max(1, int(retry)) if retry.isdecimal() else 5
            if time.monotonic() + delay > deadline:
                raise ServiceError(f"Create operation {operation} still unconfirmed. Inspect Fabric before retrying.")
            pause(delay)
            _, headers, state = client.request(f"operations/{operation}")
            if state.get("status") == "Succeeded":
                result = client.request(f"operations/{operation}/result")[2]
                break
            if state.get("status") not in ("NotStarted", "Running"):
                raise ServiceError(f"Create operation {operation} did not succeed. Inspect Fabric before retrying.")
    elif status != 201:
        raise ServiceError("Unexpected create response. Inspect Fabric before retrying.")
    if result.get("workspaceId") != destination or result.get("type") != "SemanticModel":
        raise ServiceError("Create result could not be verified. Inspect Fabric before retrying.")
    return {"status": "Created; data, actual storage and runtime not validated", "id": identifier(result.get("id"))}


def main():
    parser = argparse.ArgumentParser(description="Local operator only. Defaults to preview.")
    commands = parser.add_subparsers(dest="command", required=True)
    small = commands.add_parser("convert-small")
    small.add_argument("workspace", type=workspace_id)
    small.add_argument("item", type=identifier)
    small.add_argument("--apply", action="store_true")
    small.add_argument("--owner-confirmed-fit", action="store_true")
    create = commands.add_parser("redeploy")
    create.add_argument("source", type=workspace_id)
    create.add_argument("destination", type=workspace_id)
    create.add_argument("name")
    create.add_argument("definition", type=Path)
    create.add_argument("--apply", action="store_true")
    create.add_argument("--reviewed-bindings", action="store_true")
    args = parser.parse_args()
    try:
        client = FabricClient()
        if args.command == "convert-small":
            if args.apply and not args.owner_confirmed_fit:
                parser.error("--apply requires --owner-confirmed-fit")
            outcome = convert(client, args.workspace, args.item, apply=args.apply)
        else:
            if args.apply and not args.reviewed_bindings:
                parser.error("--apply requires --reviewed-bindings")
            with args.definition.open(encoding="utf-8-sig") as file:
                outcome = redeploy(client, args.source, args.destination, args.name, json.load(file), apply=args.apply)
        print(json.dumps(outcome, indent=2))
    except (OSError, ValueError, ServiceError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
