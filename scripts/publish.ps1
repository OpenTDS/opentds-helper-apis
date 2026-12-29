<#
.SYNOPSIS
  Copies the tested state of a private development repository to its public repository, as ONE commit.

.DESCRIPTION
  Run it in the private repository's folder. It never pushes: it leaves one new commit
  in your local folder of the public repository, for you to look over and push.

  The new commit holds exactly the files of the private repository's last commit, and
  its parent is the public repository's last commit. None of the private commits, and
  none of their messages, go with it.

  It stops, and changes nothing, unless:
   1. everything here is committed and pushed, on main;
   2. the public folder is clean, and level with the public repository on GitHub;
   3. the public repository holds nothing that this one has never had (someone changed
      it directly: bring that change here first, or it would be lost);
   4. this exact commit has been deployed by "Deploy to AWS" with its regression suite
      and load test both green (-SkipTestCheck to override);
   5. no file, file name or commit message holds a word from tests/private-words.txt.
      There is no override for this one;
   6. the lines being added hold nothing that looks like an AWS key, a private key, a
      GitHub token or an AWS account number (-AcceptFindings, once you have looked).

  Everything committed here is published, so keep private notes out of this repository,
  or in a git-ignored file.

  Set-up: the remote 'origin' is the private repository and 'public' is the public one.

.EXAMPLE
  .\scripts\publish.ps1 -CheckOnly
  (runs every check and shows what would be published)
.EXAMPLE
  .\scripts\publish.ps1 -Message "1.6.0: jwt service"
#>
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
[CmdletBinding()]
param(
    [string]$Message,
    [string]$PublicFolder,
    [switch]$CheckOnly,
    [switch]$SkipTestCheck,
    [switch]$AcceptFindings
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

function Invoke-Native {
    # Runs a command (first argument) and returns its output lines; throws on a failure.
    $ErrorActionPreference = 'Continue'
    $exe = $args[0]; $rest = @($args | Select-Object -Skip 1)
    $out = & $exe @rest 2>&1
    if ($LASTEXITCODE -ne 0) { throw "$exe $($rest -join ' ') failed:`n$($out -join "`n")" }
    return @($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | ForEach-Object { "$_" })
}
function Get-Line { return [string](@(Invoke-Native @args) + '')[0] }      # the first line, or ''
function Stop-Publish([string]$Why) {
    Write-Host "`nNOT PUBLISHED: $Why" -ForegroundColor Red
    exit 1
}
function Write-Ok([string]$What) { Write-Host "  OK  $What" -ForegroundColor Green }
function Write-Lines([string]$Path, [string[]]$Lines) {
    # UTF-8 without a byte-order mark, LF: what git reads.
    [System.IO.File]::WriteAllText($Path, (($Lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
}

$temp = Join-Path ([System.IO.Path]::GetTempPath()) ('publish-' + [guid]::NewGuid().ToString('N') + '.txt')
try {
    # ------------------------------------------------------------ 1. this repository
    Write-Host "`n== Private repository" -ForegroundColor Cyan
    $remotes = @(Invoke-Native git remote)
    if ($remotes -notcontains 'origin' -or $remotes -notcontains 'public') {
        Stop-Publish "this folder needs two remotes: 'origin' (the private repository) and 'public' (the public one)."
    }
    $slug = '(?:github\.com[:/])([^/]+/.+?)(?:\.git)?/?$'
    $privateUrl = Get-Line git remote get-url origin
    $publicUrl = Get-Line git remote get-url public
    if ($privateUrl -eq $publicUrl) { Stop-Publish "'origin' and 'public' are the same repository." }
    $privateRepo = if ($privateUrl -match $slug) { $Matches[1] } else { $privateUrl }
    $publicRepo = if ($publicUrl -match $slug) { $Matches[1] } else { $publicUrl }
    Write-Host "  from  $privateRepo`n  to    $publicRepo"
    $branch = Get-Line git rev-parse --abbrev-ref HEAD
    if ($branch -ne 'main') { Stop-Publish "this folder is on '$branch', not main." }
    if (@(Invoke-Native git status --porcelain).Count) { Stop-Publish 'there are uncommitted changes here. Commit and push them, or put them aside, first.' }
    Invoke-Native git fetch --quiet origin main | Out-Null
    Invoke-Native git fetch --quiet public main | Out-Null
    $head = Get-Line git rev-parse HEAD
    if ($head -ne (Get-Line git rev-parse origin/main)) { Stop-Publish 'this folder and the private repository on GitHub differ. Push (or pull) first.' }
    $short = $head.Substring(0, 7)
    $tree = Get-Line git rev-parse 'HEAD^{tree}'
    Write-Ok "$short is committed and pushed"

    # ------------------------------------------------------------ 2, 3. the public repository
    Write-Host "`n== Public repository" -ForegroundColor Cyan
    if (-not $PublicFolder) { $PublicFolder = Join-Path (Split-Path -Parent $root) (($publicRepo -split '[/\\]')[-1]) }
    if (-not (Test-Path (Join-Path $PublicFolder '.git'))) { Stop-Publish "no git folder at $PublicFolder. Clone $publicRepo there, or give -PublicFolder." }
    $PublicFolder = (Resolve-Path $PublicFolder).Path
    $folderUrl = Get-Line git -C $PublicFolder remote get-url origin
    if (($folderUrl -replace '(\.git)?/?$', '') -ne ($publicUrl -replace '(\.git)?/?$', '')) { Stop-Publish "$PublicFolder belongs to $folderUrl, not $publicUrl." }
    if ((Get-Line git -C $PublicFolder rev-parse --abbrev-ref HEAD) -ne 'main') { Stop-Publish "$PublicFolder is not on main." }
    if (@(Invoke-Native git -C $PublicFolder status --porcelain).Count) { Stop-Publish "there are uncommitted changes in $PublicFolder." }
    $publicHead = Get-Line git rev-parse public/main
    Invoke-Native git -C $PublicFolder fetch --quiet origin main | Out-Null
    $folderHead = Get-Line git -C $PublicFolder rev-parse HEAD
    if ($folderHead -ne $publicHead) {
        Stop-Publish "$PublicFolder is not level with GitHub. If it holds a commit that you have not pushed (an earlier publish, perhaps), push it; otherwise run git pull there."
    }
    Write-Ok "$PublicFolder is clean and level with GitHub ($($publicHead.Substring(0, 7)))"

    $publicTree = Get-Line git rev-parse 'public/main^{tree}'
    if ($publicTree -eq $tree) { Write-Host "`nNothing to publish: the public repository already holds these files." -ForegroundColor Green; exit 0 }
    if (@(Invoke-Native git log --format=%T HEAD) -notcontains $publicTree) {
        Stop-Publish 'the public repository was changed directly, and that change is not here. Publishing would undo it. Bring it into this repository first.'
    }
    Write-Ok 'the public repository holds nothing that is missing here'

    # ------------------------------------------------------------ 4. tested
    Write-Host "`n== Tests" -ForegroundColor Cyan
    if ($SkipTestCheck) {
        Write-Warning "-SkipTestCheck: not checking that $short passed its tests."
    } else {
        if (-not (Get-Command gh -ErrorAction SilentlyContinue)) { Stop-Publish 'the GitHub CLI (gh) is needed to check the tests: winget install GitHub.cli, then gh auth login.' }
        $passed = $null
        $runs = ((Invoke-Native gh run list --repo $privateRepo --workflow deploy.yml --commit $head --limit 20 --json 'databaseId,conclusion,url') -join "`n") | ConvertFrom-Json
        foreach ($run in @($runs | Where-Object { $_ })) {
            if ($run.conclusion -ne 'success') { continue }
            # A check-only run succeeds too, with both of these skipped.
            $view = ((Invoke-Native gh run view $run.databaseId --repo $privateRepo --json jobs) -join "`n") | ConvertFrom-Json
            $good = @($view.jobs | Where-Object { $_.conclusion -eq 'success' } | ForEach-Object { $_.name })
            if (@($good -like 'regression*').Count -and @($good -like 'loadtest*').Count) { $passed = $run; break }
        }
        if (-not $passed) {
            Stop-Publish ("$short has no green deploy with its regression suite and load test. Run:`n" +
                "  gh workflow run deploy.yml --repo $privateRepo -f environment=test -f check_only=false")
        }
        Write-Ok "$short was deployed, and passed regression and the load test: $($passed.url)"
    }

    # ------------------------------------------------------------ 5, 6. what must not go out
    Write-Host "`n== Scan" -ForegroundColor Cyan
    $wordsFile = Join-Path $root 'tests/private-words.txt'
    if (-not (Test-Path $wordsFile)) { Stop-Publish 'tests/private-words.txt is missing: one private name per line (e.g. clients). It is git-ignored.' }
    $words = @(Get-Content $wordsFile -Encoding UTF8 | ForEach-Object { $_.Trim() } | Where-Object { $_ -and -not $_.StartsWith('#') })
    if (-not $words.Count) { Stop-Publish 'tests/private-words.txt lists no words.' }
    # A word counts wherever letters and digits do not run into it: also in client_name and x-client-y.
    $escaped = @($words | ForEach-Object { [regex]::Replace($_, '[\\.\[\]()*+?{}|^$]', '\$0') })
    $wordRegex = '(^|[^A-Za-z0-9])(' + ($escaped -join '|') + ')($|[^A-Za-z0-9])'
    Write-Lines $temp @($wordRegex)
    $hits = & { $ErrorActionPreference = 'Continue'; & git grep -n -i -a -E -o -f $temp HEAD 2>&1 }
    $code = $LASTEXITCODE               # 0 found, 1 nothing found, more is an error
    if ($code -gt 1) { throw "git grep failed:`n$($hits -join "`n")" }
    $found = @(if ($code -eq 0) { $hits | ForEach-Object { ("$_" -replace '^HEAD:', '') } })
    $found += @(Invoke-Native git -c core.quotepath=false ls-tree -r --name-only HEAD | Where-Object { $_ -match $wordRegex } | ForEach-Object { "file name: $_" })
    if ($Message -match $wordRegex) { $found += 'the commit message' }
    if ($found.Count) {
        $found | Select-Object -First 30 | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
        Stop-Publish "$($found.Count) use(s) of a word in tests/private-words.txt. Remove them, commit, and test again."
    }
    Write-Ok "none of the $($words.Count) private words, in any file or file name"

    $looksLike = [ordered]@{
        'an AWS access key'     = '\b(AKIA|ASIA)[0-9A-Z]{16}\b'
        'a private key'         = 'BEGIN [A-Z ]*PRIVATE KEY'
        'a GitHub token'        = '\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})'
        'an AWS account number' = '(?<![0-9A-Za-z.])(?!123456789012|(\d)\1{11})\d{12}(?![0-9A-Za-z])'
    }
    $file = ''; $findings = @()
    foreach ($line in (Invoke-Native git -c core.quotepath=false diff --no-color --unified=0 --no-ext-diff public/main HEAD)) {
        if ($line -like '+++ *') { $file = $line.Substring(4) -replace '^b/', ''; continue }
        if ($line -notlike '+*') { continue }
        foreach ($kind in $looksLike.Keys) { if ($line -cmatch $looksLike[$kind]) { $findings += "$file`: $kind" } }
    }
    $findings = @($findings | Select-Object -Unique)
    if ($findings.Count) {
        $findings | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
        if (-not $AcceptFindings) { Stop-Publish 'the new lines hold what looks like the above. If every one is harmless (a test key, say), run again with -AcceptFindings.' }
        Write-Warning '-AcceptFindings: publishing them.'
    } else { Write-Ok 'no keys, tokens or account numbers in the new lines' }

    # ------------------------------------------------------------ the commit
    Write-Host "`n== Changes" -ForegroundColor Cyan
    Invoke-Native git -c core.quotepath=false diff --stat=110 public/main HEAD | ForEach-Object { Write-Host "  $_" }
    if ($CheckOnly) { Write-Host "`nEvery check passed. Nothing was changed. Run again without -CheckOnly, with -Message, to publish." -ForegroundColor Green; exit 0 }
    if (-not $Message) { $Message = Read-Host "`nCommit message (public)" }
    if (-not "$Message".Trim()) { Stop-Publish 'a commit message is needed.' }
    if ($Message -match $wordRegex) { Stop-Publish 'the commit message holds a private word.' }
    $email = Get-Line git config user.email
    $publicEmail = Get-Line git log -1 --format=%ae public/main
    if ($email -ne $publicEmail) { Stop-Publish "this folder commits as $email, but the public repository's last commit is by $publicEmail. Set it: git config user.email $publicEmail" }

    Write-Lines $temp @($Message.Trim(), '', "Signed-off-by: $(Get-Line git config user.name) <$email>")
    $commit = Get-Line git commit-tree $tree -p $publicHead -F $temp
    # git hands over commits by name, so give this one a name while the public folder fetches it.
    Invoke-Native git update-ref refs/publish/next $commit | Out-Null
    try { Invoke-Native git -C $PublicFolder fetch --quiet --no-tags $root refs/publish/next | Out-Null }
    finally { Invoke-Native git update-ref -d refs/publish/next | Out-Null }
    Invoke-Native git -C $PublicFolder merge --quiet --ff-only $commit | Out-Null
    if ((Get-Line git -C $PublicFolder rev-parse 'HEAD^{tree}') -ne $tree) { throw "$PublicFolder does not hold the files it should. Do not push it." }

    Write-Host "`nReady, NOT pushed: commit $($commit.Substring(0, 7)) in $PublicFolder" -ForegroundColor Green
    Write-Host "Look it over, then push and release:"
    Write-Host "  git -C `"$PublicFolder`" show --stat"
    Write-Host "  git -C `"$PublicFolder`" push"
    Write-Host "  gh workflow run release.yml --repo $publicRepo"
    Write-Host "To drop it instead, before pushing:  git -C `"$PublicFolder`" reset --hard origin/main"
    exit 0
} finally {
    if (Test-Path $temp) { Remove-Item $temp }
}
