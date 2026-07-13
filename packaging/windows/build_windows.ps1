param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$RepoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$BuildRoot = Join-Path $RepoRoot "build"
$PyInstallerDist = Join-Path $BuildRoot "pyinstaller-dist"
$WorkPath = Join-Path $BuildRoot "pyinstaller-work"
$Venv = Join-Path $RepoRoot ".venv-build"
$DistRoot = Join-Path $RepoRoot "dist"
$Stage = Join-Path $DistRoot "SoloTRPG-Windows-x64"
$ZipPath = Join-Path $DistRoot "SoloTRPG-Windows-x64.zip"
$UnicodeTestFolder = "$([char]0x53D1)$([char]0x884C)$([char]0x5305) $([char]0x4E2D)$([char]0x6587)$([char]0x8DEF)$([char]0x5F84)"
$ExtractRoot = Join-Path $BuildRoot $UnicodeTestFolder

function Remove-GeneratedItem {
    param([Parameter(Mandatory = $true)][string]$TargetPath)
    $FullPath = [IO.Path]::GetFullPath($TargetPath.Trim())
    $AllowedPrefix = $RepoRoot.TrimEnd('\') + '\'
    if (-not $FullPath.StartsWith($AllowedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove a path outside the repository: $FullPath"
    }
    if (Test-Path -LiteralPath $FullPath) {
        Remove-Item -LiteralPath $FullPath -Recurse -Force
    }
}

if (-not (Test-Path -LiteralPath (Join-Path $Venv "Scripts\python.exe"))) {
    & $Python -m venv $Venv
}
$BuildPython = Join-Path $Venv "Scripts\python.exe"
& $BuildPython -m pip install --disable-pip-version-check -r (Join-Path $RepoRoot "requirements-windows-build.txt")

Remove-GeneratedItem $PyInstallerDist
Remove-GeneratedItem $WorkPath
Remove-GeneratedItem $Stage
Remove-GeneratedItem $ZipPath
Remove-GeneratedItem ($ZipPath + ".sha256")
Remove-GeneratedItem $ExtractRoot

New-Item -ItemType Directory -Force -Path $PyInstallerDist, $WorkPath, $DistRoot | Out-Null
& $BuildPython -m PyInstaller --noconfirm --clean `
    --distpath $PyInstallerDist `
    --workpath $WorkPath `
    (Join-Path $PSScriptRoot "SoloTRPG.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed with exit code $LASTEXITCODE" }

New-Item -ItemType Directory -Force -Path $Stage | Out-Null
Get-ChildItem -Force -LiteralPath (Join-Path $PyInstallerDist "SoloTRPG") | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $Stage -Recurse -Force
}
Copy-Item -LiteralPath (Join-Path $RepoRoot "README.md") -Destination $Stage
Copy-Item -LiteralPath (Join-Path $RepoRoot "LICENSE") -Destination $Stage
$PlayerGuides = @(Get-ChildItem -File -LiteralPath $RepoRoot -Filter "*.docx")
if ($PlayerGuides.Count -ne 1) { throw "Expected exactly one player guide DOCX in the repository root." }
$PlayerGuideName = $PlayerGuides[0].Name
Copy-Item -LiteralPath $PlayerGuides[0].FullName -Destination $Stage

$ChecksumFiles = @(
    "SoloTRPG.exe",
    "README.md",
    "LICENSE",
    $PlayerGuideName
)
$ChecksumLines = foreach ($Name in $ChecksumFiles) {
    $Hash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $Stage $Name)).Hash.ToLowerInvariant()
    "$Hash  $Name"
}
$ChecksumLines | Set-Content -Encoding ascii -LiteralPath (Join-Path $Stage "SHA256SUMS.txt")

$Exe = Join-Path $Stage "SoloTRPG.exe"
$SelfTest = Start-Process -FilePath $Exe -ArgumentList "--self-test" -Wait -PassThru -WindowStyle Hidden
if ($SelfTest.ExitCode -ne 0) {
    $Report = Join-Path $env:TEMP "SoloTRPG-self-test.log"
    if (Test-Path -LiteralPath $Report) { Get-Content -LiteralPath $Report }
    throw "Packaged self-test failed with exit code $($SelfTest.ExitCode)"
}

Compress-Archive -LiteralPath $Stage -DestinationPath $ZipPath -CompressionLevel Optimal
New-Item -ItemType Directory -Force -Path $ExtractRoot | Out-Null
Expand-Archive -LiteralPath $ZipPath -DestinationPath $ExtractRoot
$ExtractedExe = Join-Path $ExtractRoot "SoloTRPG-Windows-x64\SoloTRPG.exe"
$ExtractedSelfTest = Start-Process -FilePath $ExtractedExe -ArgumentList "--self-test" -Wait -PassThru -WindowStyle Hidden
if ($ExtractedSelfTest.ExitCode -ne 0) { throw "Extracted Chinese-path self-test failed with exit code $($ExtractedSelfTest.ExitCode)" }
& $BuildPython -B (Join-Path $RepoRoot "tests\release\smoke_windows_bundle.py") $ExtractedExe
if ($LASTEXITCODE -ne 0) { throw "Packaged desktop lifecycle test failed with exit code $LASTEXITCODE" }

$ZipHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ZipPath).Hash.ToLowerInvariant()
"$ZipHash  SoloTRPG-Windows-x64.zip" | Set-Content -Encoding ascii -LiteralPath ($ZipPath + ".sha256")
Write-Host "PASS: $ZipPath"
Write-Host "SHA256: $ZipHash"
