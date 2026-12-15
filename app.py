import argparse
import json
import os
import io
import zipfile
from datetime import datetime, timezone

from flask import Flask, abort, redirect, render_template, request, send_file
from waitress import serve

from assessment import CONTENT, DEMO, DOCS, ROOT, assess, download_stem, handoff, runbook, workspace_id


def create_app(*, local_live=False, hosted=False, entra_live=False):
    if local_live and hosted or entra_live and not hosted:
        raise ValueError("The hosted app cannot use the operator's Azure CLI.")
    if local_live or entra_live:
        from fabric import FABRIC, FabricClient, ServiceError
    else:
        ServiceError = ValueError
    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=2 * 1024 * 1024, MAX_FORM_PARTS=8)

    def entra_client():
        if not entra_live:
            abort(404)
        if not request.headers.get("X-MS-CLIENT-PRINCIPAL-ID"):
            abort(401)
        access_token = request.headers.get("X-MS-TOKEN-AAD-ACCESS-TOKEN")
        if not access_token:
            raise ServiceError("Fabric access token unavailable. Sign out and reconnect, or ask your administrator about consent.")

        def delegated_token(audience):
            if audience != FABRIC:
                raise ServiceError("This sign-in only authorizes the Fabric API.")
            return access_token

        return FabricClient(token=delegated_token)

    @app.before_request
    def boundary():
        if not hosted and request.host not in ("127.0.0.1:8780", "localhost:8780"):
            abort(400)
        if request.method == "POST":
            site = request.headers.get("Sec-Fetch-Site")
            if site and site not in ("same-origin", "none"):
                abort(403)

    @app.after_request
    def private(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @app.route("/", methods=["GET", "POST"])
    def home():
        upload = request.files.get("inventory")
        mode = request.form.get("mode") or ("upload" if upload and upload.filename else "demo")
        controls = {name: request.form.get(name, "").strip()
                    for name in ("source_region", "destination_region", "destination_id")}
        view = dict(local_live=local_live, hosted=hosted, docs=DOCS, regions=CONTENT["regions"],
                    controls=controls, mode=mode, entra_live=entra_live)
        try:
            warnings = []
            overrides = {**controls, "destination_id": controls["destination_id"] or None}
            if mode == "demo":
                result = assess(DEMO, origin="Synthetic demo", **overrides)
            elif mode == "upload":
                upload = request.files.get("inventory")
                if not upload:
                    raise ValueError("Select an inventory JSON file.")
                inventory = json.loads(upload.read().decode("utf-8-sig"))
                result = assess(inventory, **overrides)
            elif (mode == "live" and local_live) or (mode == "delegated" and entra_live):
                client = entra_client() if mode == "delegated" else FabricClient()
                source = workspace_id(request.form.get("source", ""))
                destination = workspace_id(request.form.get("destination", ""))
                if source == destination:
                    raise ValueError("Choose a distinct destination workspace to check its capacity.")
                inventory, warnings = client.inventory(source, destination, power_bi_storage=mode != "delegated")
                origin = "Live Fabric metadata" if mode == "delegated" else "Live Fabric and Power BI metadata"
                result = assess(inventory, origin=origin)
                if mode == "delegated":
                    view["live_selection"] = dict(source=source, destination=destination)
            else:
                raise ValueError("This assessment mode is unavailable.")
            result["warnings"].extend(warnings)
            name = download_stem(result["name"], result["id"], "workspace")
            output = request.form.get("output")
            if output == "zip":
                return send_file(handoff(result), mimetype="application/zip", as_attachment=True,
                                 download_name=f"{name}.zip")
            if output == "runbook":
                return send_file(io.BytesIO(runbook(result).encode()), mimetype="text/markdown", as_attachment=True,
                                 download_name=f"{name}.md")
            if output == "inventory" and mode == "delegated":
                return send_file(io.BytesIO(json.dumps(inventory, indent=2).encode()), mimetype="application/json",
                                 as_attachment=True, download_name=f"{name}.inventory.json")
            if mode == "delegated":
                view["scan_log"] = dict(assessedAtUtc=datetime.now(timezone.utc).isoformat(),
                                        sourceRegion=result["source"], destinationRegion=result["destination"],
                                        verdict=result["verdict"], counts=result["counts"],
                                        blockers=result["blockers"], warnings=result["warnings"])
            return render_template("index.html", result=result, **view)
        except (ValueError, RecursionError, ServiceError) as error:
            message = ("Invalid inventory JSON." if isinstance(error, (json.JSONDecodeError, UnicodeError, RecursionError))
                       else str(error))
            return render_template("index.html", error=message, **view), 400

    @app.get("/fabric")
    def fabric_picker():
        if not entra_live:
            abort(404)
        if not request.headers.get("X-MS-CLIENT-PRINCIPAL-ID"):
            return redirect("/.auth/login/aad?post_login_redirect_uri=%2Ffabric")
        view = dict(hosted=hosted, entra_live=entra_live, docs=DOCS, regions=CONTENT["regions"], controls={})
        try:
            workspaces = sorted(entra_client().workspaces(), key=lambda entry: entry[1].casefold())
            return render_template("index.html", fabric_picker=True, workspaces=workspaces, **view)
        except (ServiceError, ValueError) as error:
            return render_template("index.html", fabric_picker=True, error=str(error), **view), 400

    @app.get("/sample-inventory.json")
    def sample():
        return send_file(io.BytesIO(json.dumps(DEMO, indent=2).encode()), mimetype="application/json",
                         as_attachment=True, download_name="sample-inventory.json")

    @app.get("/inventory-tools.zip")
    def inventory_tools():
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            for name in ("Enrich-Inventory.ps1", "NotebookMigration.ps1", "README.md"):
                output.write(ROOT / "operator-assets" / name, name)
        archive.seek(0)
        return send_file(archive, mimetype="application/zip", as_attachment=True, download_name="inventory-tools.zip")

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-live", action="store_true", help="Enable read-only Fabric assessment using your Azure CLI sign-in.")
    parser.add_argument("--app-service", action="store_true")
    args = parser.parse_args()
    if args.app_service:
        if not os.environ.get("WEBSITE_SITE_NAME"):
            parser.error("Hosted mode requires Azure App Service.")
        serve(create_app(hosted=True, local_live=args.local_live, entra_live=os.environ.get("MOVEADVISOR_ENTRA_LIVE") == "1"), host="0.0.0.0",
              port=int(os.environ.get("PORT", "8000")), max_request_body_size=2 * 1024 * 1024)
    else:
        print("Fabric Move Advisor: http://127.0.0.1:8780", flush=True)
        serve(create_app(local_live=args.local_live), host="127.0.0.1", port=8780)
