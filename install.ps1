<#
.SYNOPSIS
  One-shot installer: Open WebUI + IBM Db2 (relational + vector store) on OpenShift.
.EXAMPLE
  ./install.ps1 -Namespace openwebui-db2 -EmbeddingDimensions 768
.NOTES
  Requires the oc CLI, already logged in. Idempotent: safe to re-run.
#>
[CmdletBinding()]
param(
    [string]$Namespace = 'openwebui-db2',
    [int]$EmbeddingDimensions = 768,
    [string]$OllamaUrl = 'http://ollama.ollama.svc:11434',
    [string]$EmbeddingModel = 'nomic-embed-text:latest'
)
$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot

function Invoke-Oc {
    <# Runs oc and fails on a non-zero exit code (oc writes notices to stderr, which is not an error). #>
    & oc @args 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "oc $($args -join ' ') failed ($LASTEXITCODE)" }
}

function New-RandomSecret {
    <# Returns a random alphanumeric string of the given length. #>
    param([int]$Length = 24)
    $bytes = New-Object byte[] 64
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    ([Convert]::ToBase64String($bytes) -replace '[^A-Za-z0-9]', '').Substring(0, $Length)
}

if (-not (Get-Command oc -ErrorAction SilentlyContinue)) { throw 'oc CLI not found' }
& oc whoami *> $null
if ($LASTEXITCODE -ne 0) { throw "Not logged in: run 'oc login ...' first" }

Write-Host "==> Namespace: $Namespace"
& oc get project $Namespace *> $null
if ($LASTEXITCODE -ne 0) { Invoke-Oc new-project $Namespace | Out-Null }

Write-Host '==> Secrets (generated once, never overwritten)'
& oc get secret owui-secrets -n $Namespace *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Oc create secret generic owui-secrets -n $Namespace `
        "--from-literal=DB2INST1_PASSWORD=$(New-RandomSecret 24)" `
        "--from-literal=WEBUI_SECRET_KEY=$(New-RandomSecret 32)"
}

Write-Host '==> Db2 (Community Edition needs the privileged SCC)'
Invoke-Oc apply -n $Namespace -f "$Root/deploy/openshift/db2.yaml"
& oc adm policy add-scc-to-user privileged -z db2 -n $Namespace *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Warning "Could not grant the privileged SCC; ask a cluster admin: oc adm policy add-scc-to-user privileged -z db2 -n $Namespace"
}

Write-Host '==> Open WebUI manifests'
Invoke-Oc apply -n $Namespace -f "$Root/deploy/openshift/openwebui.yaml"
Invoke-Oc set env deployment/openwebui -n $Namespace `
    "DB2_VECTOR_INITIALIZE_MAX_VECTOR_LENGTH=$EmbeddingDimensions" `
    "OLLAMA_BASE_URL=$OllamaUrl" "RAG_OLLAMA_BASE_URL=$OllamaUrl" "RAG_EMBEDDING_MODEL=$EmbeddingModel" | Out-Null

Write-Host '==> Waiting for Db2 (first start takes several minutes)'
Invoke-Oc rollout status statefulset/db2 -n $Namespace --timeout=20m

Write-Host '==> Building the image in-cluster'
Invoke-Oc start-build openwebui -n $Namespace "--from-dir=$Root" --follow

Write-Host '==> Waiting for Open WebUI'
Invoke-Oc rollout status deployment/openwebui -n $Namespace --timeout=20m

$hostName = (& oc get route openwebui -n $Namespace -o jsonpath='{.spec.host}')
Write-Host ''
Write-Host "Open WebUI is ready: https://$hostName"
Write-Host 'The first account you create becomes the administrator.'
