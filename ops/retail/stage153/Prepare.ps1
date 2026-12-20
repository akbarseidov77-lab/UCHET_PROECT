param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_./:@-]+$')]
    [string]$SourceImage,
    [string]$Distribution = "Ubuntu"
)
$ErrorActionPreference = "Stop"
$linuxPath = (wsl.exe -d $Distribution -- wslpath -a "$PSScriptRoot").Trim()
if ($LASTEXITCODE -ne 0 -or !$linuxPath) {
    throw "Не удалось найти Git-копию в WSL."
}
wsl.exe -d $Distribution -- bash "$linuxPath/prepare-image.sh" "$SourceImage"
if ($LASTEXITCODE -ne 0) {
    throw "Сборка остановлена. Проверьте исходный образ и возможный конфликт с локальным дополнением."
}
