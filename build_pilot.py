import argparse
import zipfile
from pathlib import Path


FILES = ("app.py", "assessment.py", "planner_content.json", "requirements.txt", "templates/index.html",
         "operator-assets/NotebookMigration.ps1", "operator-assets/LakehouseCopy.py",
         "operator-assets/Enrich-Inventory.ps1", "operator-assets/README.md")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build a web-only Azure App Service deployment ZIP.")
    parser.add_argument("output", type=Path)
    parser.add_argument("--entra-pilot", action="store_true", help="Include the Fabric client for the authenticated pilot only.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    with zipfile.ZipFile(args.output, "x", zipfile.ZIP_DEFLATED) as archive:
        for name in FILES + (("fabric.py",) if args.entra_pilot else ()):
            archive.write(root / name, name)
    print(args.output.resolve())
