# Prepare your inventory locally

The public app does not sign in to Fabric or run these scripts. Use PowerShell 7.4+ and Azure CLI signed in with your own approved identity. Start with a workspace object and a complete paginated Fabric List Items inventory; the site's sample JSON shows the shape.

```powershell
pwsh -NoProfile -File .\Enrich-Inventory.ps1 -InventoryPath .\inventory.json -OutputPath .\inventory-enriched.json
pwsh -NoProfile -File .\NotebookMigration.ps1 -InventoryPath .\inventory-enriched.json -OutputDirectory "$HOME\MoveAdvisor-private-scan"
```

Enrichment checks actual semantic model storage and Lakehouse endpoint IDs. Definition collection is optional; the API requires read/write permissions to retrieve definitions, and unsupported or denied items are recorded. Keep the definition files private. Never upload definitions, credentials, or confidential inventory to the public site. The Python app can be run locally for real metadata.
