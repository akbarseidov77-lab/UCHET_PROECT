param(
    [ValidateSet("Check","Build","Apply")][string]$Action = "Check",
    [string]$Distribution = "Ubuntu",
    [string]$ReviewedImage = "",
    [string]$Candidate = "",
    [switch]$Rehearsed,
    [switch]$OwnerApproved
)
$ErrorActionPreference = "Stop"
$kit = (wsl.exe -d $Distribution -- wslpath -u "$PSScriptRoot").Trim()
if ($LASTEXITCODE -ne 0 -or !$kit) { throw "Cannot locate update kit in WSL" }
if ($Action -eq "Apply") {
    if ($Candidate -notmatch '^sha256:[a-f0-9]{64}$' -or !$Rehearsed -or !$OwnerApproved -or $ReviewedImage -notmatch '^sha256:[a-f0-9]{64}$') {
        throw "Rehearse with the local history extension and obtain owner approval first."
    }
    wsl.exe -d $Distribution -- bash "$kit/update.sh" apply "$ReviewedImage" rehearsed-owner-approved "$Candidate"
} elseif ($Action -eq "Build") {
    wsl.exe -d $Distribution -- bash "$kit/update.sh" build
} else {
    wsl.exe -d $Distribution -- bash "$kit/update.sh" check
}
if ($LASTEXITCODE -ne 0) { throw "Update stopped. Check the WSL output before proceeding." }
