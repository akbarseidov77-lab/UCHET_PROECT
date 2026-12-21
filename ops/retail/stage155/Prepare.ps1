param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_./:@-]+$')]
    [string]$SourceImage,
    [string]$Distribution = "Ubuntu",
    [ValidateSet("check", "build")]
    [string]$Mode = "check"
)
$ErrorActionPreference = "Stop"
$linuxPath = (wsl.exe -d $Distribution -- wslpath -a "$PSScriptRoot").Trim()
if ($LASTEXITCODE -ne 0 -or !$linuxPath) { throw "Не удалось найти комплект в WSL." }
wsl.exe -d $Distribution -- bash "$linuxPath/prepare-image.sh" "$SourceImage" "$Mode"
if ($LASTEXITCODE -ne 0) { throw "Подготовка остановлена. Проверьте вывод WSL." }
