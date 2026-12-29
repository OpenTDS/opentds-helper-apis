<#
.SYNOPSIS
  One-off setup, per environment, so GitHub Actions can deploy this repository into an AWS account.

.DESCRIPTION
  Run this once, from your own machine, with AWS credentials for the TARGET
  account (an admin or anyone allowed to create IAM roles).

  1. Works out your GitHub repository (owner/repo) from `git remote get-url origin`.
  2. Detects whether the account already has GitHub's OpenID Connect identity
     provider, and deploys infra/github-deploy-role.yaml as a small stack.
     That creates (if needed) the provider and an IAM role that only GitHub
     Actions jobs from YOUR repository, running in the chosen environment,
     can assume. No AWS access keys are created or stored anywhere.
  3. With the GitHub CLI (gh) signed in, it also creates the GitHub environment
     and sets that ENVIRONMENT's variables (AWS_ROLE_ARN, AWS_REGION, DOMAIN,
     STACK_NAME), so staging and production can live in different accounts and
     regions. Without gh it prints the values to set by hand.

  Run it once for each environment, signed in to THAT environment's account
  (aws sso login / aws login): staging, then production. Each role trusts only
  its own environment, so a staging job can never deploy to production.

  Afterwards: Actions tab -> "Release" (staging -> regression -> approval ->
  production), or "Deploy to AWS" for one environment.

.EXAMPLE
  .\scripts\setup-github-deploy.ps1 -Environment staging -Domain staging.example.com
.EXAMPLE
  .\scripts\setup-github-deploy.ps1 -Environment production -Domain example.com -Region us-west-1
.EXAMPLE
  .\scripts\setup-github-deploy.ps1 -Environment test -Domain test.example.com -Region ap-southeast-1 -StackName testhelper-test -VoiceRegion ap-southeast-1 -SmsRegion ap-southeast-1
  (a third environment, for a private development repository. In the same account as
  staging, give it its own stack name and region.)
.EXAMPLE
  .\scripts\setup-github-deploy.ps1 -Environment staging -Domain example.com -Repository me/opentds-helper-apis
#>
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
[CmdletBinding()]
param(
    [string]$Domain,
    [string]$Repository,
    [ValidateSet('test', 'staging', 'production')][string]$Environment = 'staging',
    [string]$Region = 'ap-southeast-2',
    [string]$StackName = 'testhelper-v1',
    [string]$VoiceRegion,
    [string]$SmsRegion,
    [string]$RoleStackName,
    [switch]$SkipGitHub
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

function Invoke-Native {
    # Runs a native command (first argument) and returns stdout; throws on a
    # non-zero exit. Plain $args, so --options pass straight through.
    $ErrorActionPreference = 'Continue'
    $exe = $args[0]
    $rest = @($args | Select-Object -Skip 1)
    $out = & $exe @rest 2>&1
    if ($LASTEXITCODE -ne 0) { throw "$exe $($rest -join ' ') failed:`n$($out -join "`n")" }
    return (($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }) -join "`n")
}

# ------------------------------------------------------------ inputs
if (-not (Get-Command aws -ErrorAction SilentlyContinue)) {
    throw 'The AWS CLI is not installed or not on PATH (Windows: winget install Amazon.AWSCLI).'
}
if (-not $Repository) {
    try {
        $url = Invoke-Native git remote get-url origin
        if ($url -match 'github\.com[:/]([^/]+)/(.+?)(\.git)?$') { $Repository = "$($Matches[1])/$($Matches[2])" }
    } catch { }
}
if (-not $Repository) { $Repository = Read-Host 'GitHub repository (owner/repo)' }
if ($Repository -notmatch '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$') { throw "'$Repository' is not owner/repo." }
if (-not $Domain) { $Domain = Read-Host 'Domain the API will use (e.g. example.com)' }
$Domain = $Domain.Trim().TrimEnd('.').ToLowerInvariant()
if (-not $RoleStackName) { $RoleStackName = "$StackName-github-$Environment" }

# GitHub names newer repositories by their immutable ids in OIDC tokens
# (repo:owner@<id>/repo@<id>:...). The role trusts that form as well as the name-only one.
$subjectPrefix = ''
$info = $null
try {
    $info = Invoke-RestMethod "https://api.github.com/repos/$Repository" -Headers @{ 'User-Agent' = 'setup-github-deploy' }
} catch {
    # A private repository looks missing without a sign-in: ask gh. (No --jq: Windows
    # PowerShell 5.1 strips the double quotes that an expression would need.)
    if (Get-Command gh -ErrorAction SilentlyContinue) {
        try { $info = (Invoke-Native gh api "repos/$Repository") | ConvertFrom-Json } catch { }
    }
}
if ($info) {
    $subjectPrefix = "repo:$($info.owner.login)@$($info.owner.id)/$($info.name)@$($info.id)"
    $Repository = $info.full_name          # exactly as GitHub spells it
}
if (-not $subjectPrefix) { Write-Warning "Could not look up $Repository on GitHub: the role will trust name-only subject claims only." }

$account = Invoke-Native aws sts get-caller-identity --query Account --output text
Write-Host "`nAccount     $account"
Write-Host "Region      $Region"
Write-Host "Repository  $Repository (environment '$Environment')"
if ($subjectPrefix) { Write-Host "Subject     ${subjectPrefix}:environment:$Environment (or the name-only form)" }
Write-Host "API stack   $StackName for $Domain"
Write-Host "Role stack  $RoleStackName"

# ------------------------------------------------------------ IAM
$providers = Invoke-Native aws iam list-open-id-connect-providers --query 'OpenIDConnectProviderList[].Arn' --output text
$haveProvider = [bool]($providers -split '\s+' | Where-Object { $_ -like '*:oidc-provider/token.actions.githubusercontent.com' })
# A provider this setup stack created earlier must stay managed by it.
$ownProvider = $false
& { $ErrorActionPreference = 'Continue'
    aws cloudformation describe-stack-resource --stack-name $RoleStackName --logical-resource-id GitHubOidcProvider --region $Region 2>&1 | Out-Null }
if ($LASTEXITCODE -eq 0) { $ownProvider = $true }
$createProvider = if ($ownProvider -or -not $haveProvider) { 'true' } else { 'false' }
Write-Host ("GitHub OIDC provider: {0}" -f $(if ($createProvider -eq 'true') { 'created/managed by this stack' } else { 'already exists - reusing it' }))

Write-Host "`n== Deploying $RoleStackName" -ForegroundColor Cyan
& aws cloudformation deploy --template-file infra/github-deploy-role.yaml --stack-name $RoleStackName `
    --region $Region --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset `
    --parameter-overrides "GitHubRepository=$Repository" "GitHubEnvironment=$Environment" `
    "StackName=$StackName" "CreateOidcProvider=$createProvider" "GitHubSubjectPrefix=$subjectPrefix"
if ($LASTEXITCODE -ne 0) { throw "Deploying $RoleStackName failed - see its events in the CloudFormation console." }

$roleArn = Invoke-Native aws cloudformation describe-stacks --stack-name $RoleStackName --region $Region `
    --query "Stacks[0].Outputs[?OutputKey=='RoleArn'].OutputValue" --output text
Write-Host "Role $roleArn" -ForegroundColor Green

# ------------------------------------------------------------ GitHub
$vars = [ordered]@{ AWS_ROLE_ARN = $roleArn; AWS_REGION = $Region; DOMAIN = $Domain; STACK_NAME = $StackName }
if ($VoiceRegion) { $vars.VOICE_REGION = $VoiceRegion }
if ($SmsRegion) { $vars.SMS_REGION = $SmsRegion }
$gh = Get-Command gh -ErrorAction SilentlyContinue
if (-not $SkipGitHub -and $gh) {
    Write-Host "`n== Configuring $Repository with gh" -ForegroundColor Cyan
    Invoke-Native gh api --method PUT "repos/$Repository/environments/$Environment" | Out-Null
    Write-Host "Environment '$Environment' ready"
    foreach ($kv in $vars.GetEnumerator()) {
        Invoke-Native gh variable set $kv.Key --body $kv.Value --repo $Repository --env $Environment | Out-Null
        Write-Host ("  variable {0,-13} = {1}" -f $kv.Key, $kv.Value)
    }
    Write-Host @"

SMS capture keys - choose one (the deploy stops until you do, so sms/receive is
never switched off by accident):
  gh secret set SMS_DEVICE_KEYS --repo $Repository --env $Environment     (the keys in sms-device-keys.txt, comma-separated)
  gh variable set SMS_RECEIVE --body off --repo $Repository --env $Environment   (no capture handsets)
"@
    if ($Environment -eq 'production') {
        Write-Host @"
Production: in Settings -> Environments -> production, add yourself under
'Required reviewers' and limit 'Deployment branches' to main. Every production
deploy then waits for your approval, after staging has passed its regression.
"@ -ForegroundColor Yellow
    }
} else {
    Write-Host "`nCreate the environment '$Environment' (Settings -> Environments) and set these as its variables:" -ForegroundColor Yellow
    foreach ($kv in $vars.GetEnumerator()) { Write-Host ("  {0,-13} {1}" -f $kv.Key, $kv.Value) }
    Write-Host "plus the secret SMS_DEVICE_KEYS, or the variable SMS_RECEIVE = off."
}
Write-Host "`nNext: Actions -> 'Deploy to AWS' -> Run workflow, environment '$Environment', 'check only' ticked for a dry run." -ForegroundColor Green
