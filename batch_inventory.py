"""Export workspace inventories and migration handoffs with a local Azure CLI identity."""

import argparse
import json
import sys
from pathlib import Path

from assessment import assess, download_stem, handoff, workspace_id
from fabric import FabricClient, ServiceError


def export_batch(client, sources, destination, output):
    destination = workspace_id(destination)
    if not sources or len(sources) > 25:
        raise ValueError("Supply 1 to 25 source workspace URLs or IDs.")
    output.mkdir()
    results, seen = [], set()
    for index, value in enumerate(sources, start=1):
        source = None
        try:
            source = workspace_id(value)
            if source in seen:
                results.append(dict(entry=index, workspaceId=source, status="Skipped", reason="Duplicate source workspace."))
                continue
            seen.add(source)
            if source == destination:
                raise ValueError("Source and destination must be different workspaces.")
            inventory, warnings = client.inventory(source, destination)
            result = assess(inventory, origin="Live Fabric and Power BI metadata")
            if result["id"] != source or result["destination_id"] != destination:
                raise ServiceError("Returned workspace IDs did not match the requested route.")
            result["warnings"].extend(warnings)
            stem = download_stem(result["name"], source, "workspace")
            json_name, zip_name = f"{stem}.inventory.json", f"{stem}.zip"
            package = handoff(result)
            with (output / json_name).open("x", encoding="utf-8") as file:
                json.dump(inventory, file, ensure_ascii=False, indent=2)
                file.write("\n")
            with (output / zip_name).open("xb") as file:
                file.write(package.getbuffer())
            results.append(dict(entry=index, workspaceId=source, name=result["name"], status="Exported",
                                route=[result["source"], result["destination"]], verdict=result["verdict"],
                                counts=result["counts"], blockers=result["blockers"], warnings=result["warnings"],
                                inventory=json_name, handoff=zip_name))
        except (ValueError, ServiceError) as error:
            results.append(dict(entry=index, workspaceId=source, status="Failed", reason=str(error)))
    with (output / "batch-summary.json").open("x", encoding="utf-8") as file:
        json.dump(results, file, ensure_ascii=False, indent=2)
        file.write("\n")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="*", help="Source workspace URLs or IDs.")
    parser.add_argument("--source-file", type=Path, help="Text file with one source workspace URL or ID per line.")
    parser.add_argument("--destination", required=True, help="Shared destination workspace URL or ID.")
    parser.add_argument("--output", required=True, type=Path, help="New directory for private exports; must not exist.")
    args = parser.parse_args()
    try:
        sources = args.sources
        if args.source_file:
            sources += [line.strip() for line in args.source_file.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        results = export_batch(FabricClient(), sources, args.destination, args.output)
    except (ValueError, OSError) as error:
        parser.exit(1, f"Batch could not finish: {error}\n")
    for result in results:
        if result["status"] == "Exported":
            counts = result["counts"]
            print(f"{result['name']}: {result['verdict']} ({counts['Blocked']} blocked, {counts['Review']} review, "
                  f"{counts['Eligible']} eligible)")
        else:
            print(f"Entry {result['entry']} ({result['status']}): {result['reason']}", file=sys.stderr)
    print(f"Summary: {args.output / 'batch-summary.json'}")
    return int(any(result["status"] == "Failed" for result in results))


if __name__ == "__main__":
    sys.exit(main())
