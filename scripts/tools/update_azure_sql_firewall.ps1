<#
.SYNOPSIS
    Adds/updates an Azure SQL Database firewall rule so your current public
    IP can connect. Run this whenever you get an IP-not-allowed error
    connecting to Azure SQL (e.g. from the initial_backtesting notebook or
    the website backend).

.DESCRIPTION
    Reads DB_SERVER from .env (repo root), strips the
    ".database.windows.net" suffix to get the logical server name, looks up
    which resource group that server lives in, fetches your current public
    IP, and creates or updates a firewall rule named after this machine's
    hostname pointing at that IP.

.NOTES
    Requires the Azure CLI (`az`) installed and `az login` already run
    once. This script does not handle login itself.
#>

$ErrorActionPreference = "Stop"

# --- 0. Make sure az CLI is available and logged in ---
if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    Write-Error "Azure CLI not found. Install it from https://learn.microsoft.com/en-us/cli/azure/install-azure-cli and run 'az login' first."
    exit 1
}

$account = az account show 2>$null | ConvertFrom-Json
if (-not $account) {
    Write-Error "Not logged in to Azure CLI. Run 'az login' first."
    exit 1
}
Write-Host "Using Azure subscription: $($account.name)" -ForegroundColor Cyan

# --- 1. Read DB_SERVER out of .env ---
$envPath = Join-Path $PSScriptRoot "..\..\.env"
if (-not (Test-Path $envPath)) {
    Write-Error ".env not found at $envPath"
    exit 1
}

$dbServerLine = Get-Content $envPath | Where-Object { $_ -match '^\s*DB_SERVER\s*=' } | Select-Object -First 1
if (-not $dbServerLine) {
    Write-Error "DB_SERVER not set in .env"
    exit 1
}
$fqdn = ($dbServerLine -split '=', 2)[1].Trim()
$serverName = $fqdn -replace '\.database\.windows\.net$', ''
Write-Host "Azure SQL server: $serverName" -ForegroundColor Cyan

# --- 2. Find which resource group this server lives in ---
$matches = az sql server list --query "[?name=='$serverName'].resourceGroup" -o tsv
if (-not $matches) {
    Write-Error "Could not find a SQL server named '$serverName' in this subscription. Check you're logged into the right Azure account/subscription (az account show / az account set --subscription <name>)."
    exit 1
}
$resourceGroup = ($matches -split "`n")[0].Trim()
Write-Host "Resource group: $resourceGroup" -ForegroundColor Cyan

# --- 3. Get current public IP ---
$currentIp = (Invoke-RestMethod -Uri "https://api.ipify.org?format=json").ip
Write-Host "Current public IP: $currentIp" -ForegroundColor Cyan

# --- 4. Create or update the firewall rule ---
$ruleName = "dev-$($env:COMPUTERNAME)"

# `list` + filter (rather than `show`) avoids az CLI writing a
# ResourceNotFound error to stderr when the rule doesn't exist yet, which
# PowerShell 5.1 turns into a terminating NativeCommandError under
# $ErrorActionPreference = "Stop" even when redirected to $null.
$existing = az sql server firewall-rule list `
    --resource-group $resourceGroup `
    --server $serverName `
    --query "[?name=='$ruleName']" -o tsv

if ($existing) {
    az sql server firewall-rule update `
        --resource-group $resourceGroup `
        --server $serverName `
        --name $ruleName `
        --start-ip-address $currentIp `
        --end-ip-address $currentIp | Out-Null
    Write-Host "Updated firewall rule '$ruleName' -> $currentIp" -ForegroundColor Green
} else {
    az sql server firewall-rule create `
        --resource-group $resourceGroup `
        --server $serverName `
        --name $ruleName `
        --start-ip-address $currentIp `
        --end-ip-address $currentIp | Out-Null
    Write-Host "Created firewall rule '$ruleName' -> $currentIp" -ForegroundColor Green
}

Write-Host "Done. It can take a minute or two for the rule to take effect." -ForegroundColor Yellow
