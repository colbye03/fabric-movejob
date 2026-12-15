#Requires -Version 7.4
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$InventoryPath,
    [Parameter(Mandatory)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'
$inventory = Get-Content -LiteralPath $InventoryPath -Raw | ConvertFrom-Json -AsHashtable
if ($inventory.synthetic) { throw 'Use a real workspace inventory, not the synthetic demo.' }
$workspace = [guid]::ParseExact($inventory.workspace.id, 'D')
if ($workspace -eq [guid]::Empty -or $inventory.items -isnot [array]) { throw 'Invalid workspace inventory.' }
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
if (Test-Path -LiteralPath $output) { throw 'Output already exists. Choose a new path.' }
$null = Get-Command az -ErrorAction Stop

function Read-Metadata($Url, $Resource) {
    $json = az rest --method get --url $Url --resource $Resource --only-show-errors --output json
    if ($LASTEXITCODE -ne 0) { throw "Read-only request failed: $Url" }
    ($json -join "`n") | ConvertFrom-Json -AsHashtable
}

$ids = @{}
foreach ($item in $inventory.items) {
    $id = [guid]::ParseExact($item.id, 'D')
    if ($id -eq [guid]::Empty -or $ids.ContainsKey($id) -or
        ($item.workspaceId -and [guid]$item.workspaceId -ne $workspace)) { throw "Invalid or duplicate item ID: $id" }
    $ids[$id] = $item
}
foreach ($item in $inventory.items) {
    $id = [guid]$item.id
    if ($item.type -eq 'SemanticModel') {
        $item.Remove('storageFormat')
        $item.storageEvidence = @{ status = 'Unavailable' }
        try {
            $model = Read-Metadata "https://api.powerbi.com/v1.0/myorg/groups/$workspace/datasets/${id}?`$expand=actualStorage" 'https://analysis.windows.net/powerbi/api'
            if ([guid]$model.id -ne $id) { throw 'Response dataset ID did not match.' }
            if ($model.targetStorageMode -is [string] -and $model.targetStorageMode.Trim()) {
                $item.storageEvidence.target = $model.targetStorageMode
            }
            if ($model.actualStorage -and ([guid]$model.actualStorage.Id -ne $id)) { throw 'Actual storage ID did not match.' }
            if ($model.actualStorage.storageMode -is [string] -and $model.actualStorage.storageMode.Trim()) {
                $item.storageEvidence.actual = $model.actualStorage.storageMode
            }
            if ($item.storageEvidence.actual -in @('Abf', 'PremiumFiles')) {
                $item.storageEvidence.status = 'Verified'
            } else {
                Write-Warning "Actual storage was unavailable or unsupported for model $id. Check permissions or verify the model settings in Fabric."
            }
        } catch {
            Write-Warning "Could not verify storage for model ${id}: $($_.Exception.Message)"
        }
    }
}

foreach ($item in $inventory.items) {
    if ($item.type -eq 'SQLEndpoint') { $item.Remove('parentLakehouseId') }
}
$parents = @{}
$ambiguous = [Collections.Generic.HashSet[guid]]::new()
foreach ($item in $inventory.items) {
    if ($item.type -ne 'Lakehouse') { continue }
    $id = [guid]$item.id
    try {
        $lakehouse = Read-Metadata "https://api.fabric.microsoft.com/v1/workspaces/$workspace/lakehouses/$id" 'https://api.fabric.microsoft.com'
        if ([guid]$lakehouse.id -ne $id -or [guid]$lakehouse.workspaceId -ne $workspace) { throw 'Response lakehouse identity did not match.' }
        $endpoint = [guid]::Empty
        if ([guid]::TryParse($lakehouse.properties.sqlEndpointProperties.id, [ref]$endpoint) -and $ids[$endpoint].type -eq 'SQLEndpoint') {
            if ($parents.ContainsKey($endpoint)) {
                $null = $ambiguous.Add($endpoint)
                Write-Warning "More than one lakehouse reported endpoint $endpoint; leaving the parent unverified."
            } else {
                $parents[$endpoint] = $id.ToString()
            }
        }
        foreach ($endpoint in $parents.Keys) {
            if (!$ambiguous.Contains($endpoint)) { $ids[$endpoint].parentLakehouseId = $parents[$endpoint] }
        }
    } catch {
        Write-Warning "Could not verify endpoint for lakehouse ${id}: $($_.Exception.Message)"
    }
}

$bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $inventory -Depth 40))
$file = [IO.File]::Open($output, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
try { $file.Write($bytes, 0, $bytes.Length) } finally { $file.Dispose() }
Write-Output "Enriched inventory: $output"
