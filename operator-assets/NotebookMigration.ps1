#Requires -Version 7.4
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High', DefaultParameterSetName = 'Export')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Collect')]
    [string]$InventoryPath,
    [Parameter(Mandatory, ParameterSetName = 'Collect')]
    [string]$OutputDirectory,
    [Parameter(Mandatory, ParameterSetName = 'Export')]
    [switch]$ExportDefinition,
    [Parameter(Mandatory, ParameterSetName = 'Create')]
    [switch]$CreateDestination,
    [Parameter(Mandatory, ParameterSetName = 'Create')]
    [guid]$DestinationWorkspaceId,
    [Parameter(Mandatory, ParameterSetName = 'Create')]
    [ValidateNotNullOrWhiteSpace()]
    [string]$DestinationName,
    [Parameter(Mandatory, ParameterSetName = 'Create')]
    [switch]$ReviewedDefinition,
    [Parameter(ParameterSetName = 'Create')]
    [switch]$ReviewedDataflowBindings,
    [Parameter(ParameterSetName = 'Create')]
    [string]$ReviewedDataflowPath,
    [string]$ManifestPath = (Join-Path $PSScriptRoot $(if ($PSCommandPath -like '*\DataflowMigration.ps1' -or
        $PSCommandPath -like '*/DataflowMigration.ps1') { 'dataflow-source.json' } else { 'notebook-source.json' })),
    [string]$DefinitionPath,
    [securestring]$Token
)

$ErrorActionPreference = 'Stop'
$base = 'https://api.fabric.microsoft.com/v1'

function Invoke-Fabric($Method, $Path, $Body) {
    $request = @{
        Method = $Method
        Uri = "$base/$Path"
        Authentication = 'Bearer'
        Token = $Token
        MaximumRedirection = 0
        SkipHttpErrorCheck = $true
        ConnectionTimeoutSeconds = 30
        OperationTimeoutSeconds = 60
    }
    if ($null -ne $Body) {
        $request.Body = ConvertTo-Json -InputObject $Body -Depth 20 -Compress
        $request.ContentType = 'application/json; charset=utf-8'
    }
    Invoke-WebRequest @request
}

function Assert-Status($Response, [int[]]$Expected) {
    if ([int]$Response.StatusCode -notin $Expected) {
        $code = ($Response.Content | ConvertFrom-Json -ErrorAction SilentlyContinue).errorCode
        $hint = if ($code -match '^[a-zA-Z0-9_]{1,100}$') { " ($code)" } else { '' }
        throw "Fabric returned HTTP $($Response.StatusCode)$hint. No request was automatically replayed."
    }
}

function Read-FabricJson($Response) {
    $content = $Response.Content
    if ($content -is [byte[]]) { $content = [Text.Encoding]::UTF8.GetString($content) }
    if ([string]::IsNullOrWhiteSpace($content)) { throw 'Fabric returned an empty JSON response.' }
    ConvertFrom-Json -InputObject $content
}

function Wait-ForFabric($InitialResponse) {
    $operationId = [guid]::Empty
    $idHeader = [string]($InitialResponse.Headers['x-ms-operation-id'] | Select-Object -First 1)
    if (-not [guid]::TryParseExact($idHeader, 'D', [ref]$operationId)) {
        $location = [string]($InitialResponse.Headers['Location'] | Select-Object -First 1)
        if ($location -notmatch '\Ahttps://api\.fabric\.microsoft\.com/v1/operations/([0-9a-f-]{36})\z' -or
            -not [guid]::TryParseExact($Matches[1], 'D', [ref]$operationId)) {
            throw 'Fabric returned 202 without a usable operation ID.'
        }
    }
    $response = $InitialResponse
    $path = "operations/$operationId"
    $deadline = [Diagnostics.Stopwatch]::StartNew()
    $phase = 'state'
    try {
        while ($true) {
            $delay = 0
            $header = [string]($response.Headers['Retry-After'] | Select-Object -First 1)
            if (-not [int]::TryParse($header, [ref]$delay) -or $delay -lt 1) { $delay = 5 }
            if ($deadline.Elapsed.TotalSeconds + $delay -ge 900) { throw 'Polling time limit reached.' }
            Start-Sleep -Seconds $delay
            if ($phase -eq 'result') {
                $response = Invoke-Fabric GET "$path/result"
                if ($response.StatusCode -eq 429) { continue }
                Assert-Status $response @(200, 201)
                return (Read-FabricJson $response)
            }
            $response = Invoke-Fabric GET $path
            if ($response.StatusCode -eq 429) { continue }
            Assert-Status $response @(200)
            $state = Read-FabricJson $response
            switch ($state.status) {
                'Succeeded' { $phase = 'result' }
                'NotStarted' { }
                'Running' { }
                default {
                    $status = if ($state.status -match '^[a-zA-Z]{1,40}$') { $state.status } else { 'unknown' }
                    throw "Operation finished or stalled with unexpected status: $status."
                }
            }
        }
    } catch {
        throw "Fabric operation $($operationId): $($_.Exception.Message) Check its state before retrying."
    }
}

function Get-NotebookContentPart($Definition) {
    $content = @($Definition.parts | Where-Object { $_.path -cin @('notebook-content.ipynb', 'artifact.content.ipynb') })
    if ($content.Count -ne 1 -or $content[0].payloadType -cne 'InlineBase64' -or
        $content[0].payload -isnot [string] -or [string]::IsNullOrWhiteSpace($content[0].payload)) {
        throw 'Expected exactly one InlineBase64 ipynb notebook content part.'
    }
    $null = Read-NotebookContent $content[0]
    $content[0]
}

function Read-NotebookContent($Part) {
    $bytes = [Convert]::FromBase64String($Part.payload)
    $notebook = [Text.UTF8Encoding]::new($false, $true).GetString($bytes) | ConvertFrom-Json
    if ($notebook.nbformat -ne 4 -or $notebook.cells -isnot [array]) {
        throw 'Notebook content is not a supported ipynb v4 document.'
    }
    $notebook
}

function Get-CellSource($Cell) {
    if ($Cell.source -is [string]) { return $Cell.source }
    if ($Cell.source -is [array] -and !@($Cell.source | Where-Object { $_ -isnot [string] }).Count) {
        return ($Cell.source -join '')
    }
    throw 'Notebook contains a cell with an invalid source field.'
}

function Assert-NotebookCells($Expected, $Actual) {
    if ($Expected.cells.Count -ne $Actual.cells.Count) {
        throw "Cell count differs: expected $($Expected.cells.Count), got $($Actual.cells.Count)."
    }
    for ($index = 0; $index -lt $Expected.cells.Count; $index++) {
        $left = $Expected.cells[$index]
        $right = $Actual.cells[$index]
        if ($left.cell_type -cne $right.cell_type -or
            ![string]::Equals((Get-CellSource $left), (Get-CellSource $right), [StringComparison]::Ordinal)) {
            throw "Cell $($index + 1) type or source text differs."
        }
    }
}

function Read-DataflowParts($Definition) {
    $parts = @{}
    foreach ($part in $Definition.parts) {
        if ($part.path -ceq '.platform') { continue }
        if ($part.path -cnotmatch '\A(mashup\.pq|queryMetadata\.json|[^/\\\x00-\x1f]+\.mdf)\z' -or
            $parts.ContainsKey($part.path) -or $part.payloadType -cne 'InlineBase64') {
            throw 'Unexpected Dataflow definition part. Inspect the definition manually.'
        }
        $parts[$part.path] = [Text.UTF8Encoding]::new($false, $true).GetString([Convert]::FromBase64String($part.payload))
    }
    if (!$parts['mashup.pq'] -or !$parts['queryMetadata.json']) { throw 'Dataflow definition requires mashup.pq and queryMetadata.json.' }
    $metadata = $parts['queryMetadata.json'] | ConvertFrom-Json
    if ($metadata.formatVersion -cne '202502') { throw 'Unsupported Dataflow definition format version.' }
    $parts
}

function Assert-DataflowPart($Name, [string]$Expected, [string]$Actual) {
    if ($Name -ceq 'queryMetadata.json') {
        $left = [System.Text.Json.Nodes.JsonNode]::Parse($Expected)
        $right = [System.Text.Json.Nodes.JsonNode]::Parse($Actual)
        $same = [System.Text.Json.Nodes.JsonNode]::DeepEquals($left, $right)
    } else {
        $same = [string]::Equals($Expected, $Actual, [StringComparison]::Ordinal)
    }
    if (!$same) { throw "Dataflow definition part differs: $Name. Inspect for changed settings or bindings." }
}

function Read-DataflowSchedules($Workspace, $Item, $JobType) {
    $path = "workspaces/$Workspace/items/$Item/jobs/$JobType/schedules"
    $next = $path
    $seen = [Collections.Generic.HashSet[string]]::new()
    $schedules = @()
    while ($next) {
        if ($seen.Count -ge 100 -or !$seen.Add($next)) { throw 'Repeated or excessive schedule pagination.' }
        $response = Invoke-Fabric GET $next
        Assert-Status $response @(200)
        $page = Read-FabricJson $response
        if ($page.value -isnot [array]) { throw 'Invalid schedule list response.' }
        $schedules += @($page.value | Select-Object id, enabled, configuration, executionData)
        $next = if ($page.continuationToken) {
            "${path}?continuationToken=$([uri]::EscapeDataString($page.continuationToken))"
        } elseif ($page.continuationUri) {
            throw 'Schedule response supplied a continuation URI without a token.'
        }
    }
    return ,$schedules
}

function Save-NewJson($Path, $Value) {
    $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $Value -Depth 100))
    $file = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try { $file.Write($bytes, 0, $bytes.Length) } finally { $file.Dispose() }
}

if ($PSCmdlet.ParameterSetName -eq 'Collect') {
    $inventory = Get-Content -LiteralPath $InventoryPath -Raw | ConvertFrom-Json -AsHashtable
    if ($inventory.synthetic -or $inventory.items -isnot [array]) { throw 'Expected a real workspace inventory with an items array.' }
    $workspaceId = [guid]::ParseExact($inventory.workspace.id, 'D')
    if ($workspaceId -eq [guid]::Empty) { throw 'Workspace ID cannot be empty.' }
    $ids = [Collections.Generic.HashSet[guid]]::new()
    foreach ($item in $inventory.items) {
        $id = [guid]::ParseExact($item.id, 'D')
        if ($id -eq [guid]::Empty -or !$ids.Add($id) -or
            ($item.workspaceId -and [guid]$item.workspaceId -ne $workspaceId)) { throw "Invalid, duplicate or foreign item: $id" }
    }

    $output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
    if (Test-Path -LiteralPath $output) { throw 'Output directory already exists. Choose a new path outside the repository.' }
    if (-not $PSCmdlet.ShouldProcess($output, "Collect public definitions from workspace $workspaceId (no Fabric writes)")) { return }
    if ($null -eq $Token) {
        $null = Get-Command az -ErrorAction Stop
        $accessToken = az account get-access-token --resource https://api.fabric.microsoft.com --query accessToken -o tsv --only-show-errors
        if ($LASTEXITCODE -ne 0 -or !$accessToken) { throw 'Azure CLI did not provide a Fabric token. Sign into the correct tenant and retry.' }
        $Token = ConvertTo-SecureString $accessToken -AsPlainText -Force
        Remove-Variable accessToken
    }
    $null = New-Item -ItemType Directory -Path $output -ErrorAction Stop
    $inventory.definitionScanUtc = [DateTime]::UtcNow.ToString('o')
    $inventory.Remove('definitionScanStopped')
    foreach ($item in $inventory.items) {
        $item.definitionEvidence = @{ status = 'Skipped'; reason = 'Not reached by this collection run.' }
    }
    foreach ($item in $inventory.items) {
        $id = [guid]$item.id
        if ($item.type -in @('Lakehouse', 'Warehouse', 'SQLEndpoint') -and
            $item.displayName -match '^(StagingLakehouse|StagingWarehouse)ForDataflows(_|$)') {
            $item.definitionEvidence = @{ status = 'Skipped'; reason = 'Probable Dataflow Gen2 staging: rebuild the flow, not its managed staging.' }
            continue
        }
        if ($item.type -notin @('Notebook', 'SemanticModel', 'Report', 'PaginatedReport', 'DataPipeline', 'Lakehouse',
            'Warehouse', 'Environment', 'DataAgent', 'Eventhouse', 'Eventstream', 'KQLDatabase', 'KQLQueryset',
            'KQLDashboard', 'DataflowGen2', 'MirroredAzureDatabricksCatalog', 'MirroredDatabase', 'SparkJobDefinition')) {
            $item.definitionEvidence = @{ status = 'Skipped'; reason = 'No definition collector configured for this item type.' }
            continue
        }
        try {
            $suffix = if ($item.type -eq 'Notebook') { '?format=ipynb' } else { '' }
            $response = Invoke-Fabric POST "workspaces/$workspaceId/items/$id/getDefinition$suffix"
            Assert-Status $response @(200, 202)
            $result = if ($response.StatusCode -eq 202) { Wait-ForFabric $response } else { Read-FabricJson $response }
            if ($result.definition.parts -isnot [array] -or !$result.definition.parts.Count -or
                @($result.definition.parts | Where-Object { !$_.path -or $_.payload -isnot [string] -or $_.payloadType -ne 'InlineBase64' }).Count) {
                throw 'Response did not contain a supported definition parts array.'
            }
            $filename = "$id.definition.json"
            $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $result.definition -Depth 20))
            $file = [IO.File]::Open((Join-Path $output $filename), [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
            try { $file.Write($bytes, 0, $bytes.Length) } finally { $file.Dispose() }
            $item.definitionEvidence = @{ status = 'Exported'; partCount = $result.definition.parts.Count }
        } catch {
            $reason = $_.Exception.Message
            $item.definitionEvidence = @{ status = 'Unavailable'; reason = $reason }
            Write-Warning "Definition unavailable for ${id}: $reason"
            if ($reason -match '^Fabric returned HTTP (401|429)\b') {
                $inventory.definitionScanStopped = 'Collection stopped after authentication failure or throttling. Retry in a new directory.'
                break
            }
        }
    }
    $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $inventory -Depth 40))
    $file = [IO.File]::Open((Join-Path $output 'inventory-with-definitions.json'), [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try { $file.Write($bytes, 0, $bytes.Length) } finally { $file.Dispose() }
    Write-Output "Collection finished. Upload inventory-with-definitions.json for results; keep definition files private: $output"
    return
}

$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
if ($manifest.synthetic -cne $false -or $manifest.type -cnotin @('Notebook', 'DataflowGen2')) {
    throw 'Only non-demo Notebook and confirmed Dataflow Gen2 migration packs can run.'
}
$dataflow = $manifest.type -ceq 'DataflowGen2'
if (!$DefinitionPath) {
    $DefinitionPath = Join-Path $PSScriptRoot $(if ($dataflow) { 'dataflow-definition.json' } else { 'notebook-definition.json' })
}
$collection = if ($dataflow) { 'dataflows' } else { 'notebooks' }
$formatQuery = if ($dataflow) { '' } else { '?format=ipynb' }
$sourceId = [guid]::ParseExact($manifest.sourceWorkspaceId, 'D')
$notebookId = [guid]::ParseExact($manifest.itemId, 'D')
if ($sourceId -eq [guid]::Empty -or $notebookId -eq [guid]::Empty) { throw 'Source IDs cannot be empty.' }

if ($PSCmdlet.ParameterSetName -eq 'Export') {
    if (-not $ExportDefinition) { throw 'Specify -ExportDefinition.' }
    $output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DefinitionPath)
    if ((Test-Path -LiteralPath $output) -or ($dataflow -and (Test-Path -LiteralPath "$output.review.json"))) {
        throw "Definition or review already exists: $output. Choose another path."
    }
    if (-not $PSCmdlet.ShouldProcess($output, "Read $($manifest.type) $notebookId public definition from $sourceId and save locally")) { return }
    if ($null -eq $Token) { $Token = Read-Host 'Fabric API access token' -AsSecureString }
    $response = Invoke-Fabric POST "workspaces/$sourceId/$collection/$notebookId/getDefinition$formatQuery"
    Assert-Status $response @(200, 202)
    $result = if ($response.StatusCode -eq 202) { Wait-ForFabric $response } else { Read-FabricJson $response }
    if ($dataflow) {
        $parts = Read-DataflowParts $result.definition
        $metadata = $parts['queryMetadata.json'] | ConvertFrom-Json
        $review = @{
            sourceWorkspaceId = $sourceId; sourceItemId = $notebookId; definitionText = $parts
            queries = $metadata.queriesMetadata; connections = $metadata.connections
            gatewayId = $metadata.gatewayObjectId; parametric = $metadata.parametric
            bindingHints = @($parts['mashup.pq'] -split '\r?\n' | Where-Object {
                $_ -match 'IsParameterQuery|DataDestinations|workspaceId|lakehouseId|warehouseId|destination'
            })
        }
        $review.schedules = @(foreach ($jobType in 'execute', 'Refresh') {
            try {
                @{ jobType = $jobType; status = 'Collected'; entries = (Read-DataflowSchedules $sourceId $notebookId $jobType) }
            } catch {
                Write-Warning "Schedule collection for $jobType failed; check the Fabric Schedule page. $($_.Exception.Message)"
                @{ jobType = $jobType; status = 'Unavailable'; error = $_.Exception.Message }
            }
        })
        Save-NewJson "$output.review.json" $review
    } else {
        $null = Get-NotebookContentPart $result.definition
    }
    Save-NewJson $output $result.definition
    Write-Output "Saved public definition only: $output"
    return
}

if (-not $CreateDestination -or -not $ReviewedDefinition -or $DestinationWorkspaceId -eq $sourceId -or
    $DestinationWorkspaceId -eq [guid]::Empty) {
    throw 'Creation requires a different, nonempty destination workspace ID and explicit definition review.'
}
if ($dataflow) {
    if (!$ReviewedDataflowBindings) { throw 'Explicitly review parameters, source connections, and output destinations using -ReviewedDataflowBindings.' }
    if (!$ReviewedDataflowPath) { throw 'Supply a separately reviewed export using -ReviewedDataflowPath.' }
    $review = Get-Content -LiteralPath $ReviewedDataflowPath -Raw | ConvertFrom-Json -AsHashtable
    if ($review.sourceWorkspaceId -ne $sourceId.ToString() -or $review.sourceItemId -ne $notebookId.ToString() -or
        $review.definitionText -isnot [System.Collections.IDictionary]) {
        throw 'Reviewed export does not match the manifest.'
    }
    $definition = @{ parts = @(foreach ($entry in $review.definitionText.GetEnumerator()) {
        if ($entry.Key -ceq '.platform' -or $entry.Value -isnot [string]) { throw 'Invalid reviewed definition part.' }
        @{ path = $entry.Key; payloadType = 'InlineBase64'; payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($entry.Value)) }
    }) }
    $expectedParts = Read-DataflowParts $definition
    foreach ($text in $expectedParts.Values) {
        if ($text -match [regex]::Escape($sourceId.ToString()) -or $text -match [regex]::Escape($notebookId.ToString())) {
            throw 'Definition still contains the source workspace or Dataflow ID. Rebind the reviewed definition before creating.'
        }
    }
    $body = @{ displayName = $DestinationName; definition = $definition }
} else {
    $definition = Get-Content -LiteralPath $DefinitionPath -Raw | ConvertFrom-Json
    $part = Get-NotebookContentPart $definition
    $expected = Read-NotebookContent $part
    foreach ($cell in $expected.cells) { $null = Get-CellSource $cell }
    $body = @{
        displayName = $DestinationName
        definition = @{ format = 'ipynb'; parts = @(@{ path = $part.path; payloadType = 'InlineBase64'; payload = $part.payload }) }
    }
}
if (-not $PSCmdlet.ShouldProcess("$DestinationWorkspaceId / $DestinationName", "Create a new destination $($manifest.type) (no overwrite)")) { return }
if ($null -eq $Token) { $Token = Read-Host 'Fabric API access token' -AsSecureString }
try {
    $response = Invoke-Fabric POST "workspaces/$DestinationWorkspaceId/$collection" $body
    Assert-Status $response @(201, 202)
    $result = if ($response.StatusCode -eq 202) { Wait-ForFabric $response } else { Read-FabricJson $response }
    $newId = [guid]::Empty
    $expectedType = if ($dataflow) { 'Dataflow' } else { 'Notebook' }
    if (-not [guid]::TryParseExact([string]$result.id, 'D', [ref]$newId) -or $newId -eq [guid]::Empty -or
        $result.type -cne $expectedType -or $result.workspaceId -ne $DestinationWorkspaceId.ToString()) {
        throw 'Unexpected creation result; could not verify the new destination item.'
    }
} catch {
    throw "Destination creation not confirmed: $($_.Exception.Message) Inspect the destination before retrying."
}
try {
    $response = Invoke-Fabric POST "workspaces/$DestinationWorkspaceId/$collection/$newId/getDefinition$formatQuery"
    Assert-Status $response @(200, 202)
    $readback = if ($response.StatusCode -eq 202) { Wait-ForFabric $response } else { Read-FabricJson $response }
    if ($dataflow) {
        $observed = Read-DataflowParts $readback.definition
        if ($observed.Count -ne $expectedParts.Count) { throw 'Dataflow definition part count differs.' }
        foreach ($name in $expectedParts.Keys) {
            if (!$observed.ContainsKey($name)) { throw "Dataflow definition part missing: $name." }
            Assert-DataflowPart $name $expectedParts[$name] $observed[$name]
        }
    } else {
        $actual = Read-NotebookContent (Get-NotebookContentPart $readback.definition)
        Assert-NotebookCells $expected $actual
    }
} catch {
    $check = if ($dataflow) { 'definition' } else { 'cell' }
    throw "Created destination $($manifest.type) $newId in $DestinationWorkspaceId, but $check verification failed: $($_.Exception.Message) Inspect this item before retrying or running it."
}
if ($dataflow) {
    Write-Output "Created destination Dataflow $newId in $DestinationWorkspaceId. Verified definition (exact mashup and equivalent query metadata). No refresh or schedule was started."
    return
}
Write-Output "Created destination notebook $newId in $DestinationWorkspaceId. Verified all $($expected.cells.Count) cell types, order and exact source text against the submitted definition. Relink dependencies and test before executing in production."
