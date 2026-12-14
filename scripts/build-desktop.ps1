# Compile the x64 in-process WebView2 host. The SDK ZIP is build-time only.
param([string]$OutputDirectory=(Join-Path $PSScriptRoot '..\.native'), [string]$SdkPackage)
$ErrorActionPreference='Stop'
$root=(Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$build=[IO.Path]::GetFullPath($OutputDirectory)
$null=New-Item -ItemType Directory -Force -Path $build
$ver='1.0.4370.26'; $digest='1C0DACAC84B70109B3FD42F90C53A0BA942ABC3A87590D7A4E0CCD86E4A06CF4'
if (!$SdkPackage) {
    $SdkPackage=Join-Path $build "Microsoft.Web.WebView2.$ver.zip"
    if (!(Test-Path -LiteralPath $SdkPackage)) {
        Invoke-WebRequest "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$ver/microsoft.web.webview2.$ver.nupkg" -OutFile $SdkPackage -UseBasicParsing
    }
}
$SdkPackage=(Resolve-Path -LiteralPath $SdkPackage).Path
if ((Get-FileHash -LiteralPath $SdkPackage -Algorithm SHA256).Hash -ne $digest) {throw 'Unexpected WebView2 SDK digest.'}
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive=[IO.Compression.ZipFile]::OpenRead($SdkPackage)
try {
    foreach ($n in @('build/native/include/WebView2.h','build/native/include/WebView2EnvironmentOptions.h','build/native/x64/WebView2LoaderStatic.lib')) {
        $entry=$archive.GetEntry($n); if (!$entry) {throw 'Incomplete SDK'}
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,(Join-Path $build ([IO.Path]::GetFileName($n))),$true)
    }
} finally {$archive.Dispose()}
$vswhere=Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs= & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (!$vs) {throw 'Install Visual Studio C++ x64 build tools and the Windows SDK.'}
Import-Module (Join-Path $vs 'Common7\Tools\Microsoft.VisualStudio.DevShell.dll')
Enter-VsDevShell -VsInstallPath $vs -SkipAutomaticLocation -DevCmdArguments '-arch=x64 -host_arch=x64' | Out-Null
Push-Location -LiteralPath $build
try {
    & rc.exe /nologo /fo brand.res (Join-Path $root 'desktop/brand.rc')
    if ($LASTEXITCODE -ne 0) {throw 'Desktop resource build failed.'}
    & cl.exe /nologo /std:c++20 /EHsc /O2 /MT /W3 /utf-8 /DUNICODE /D_UNICODE /DNOMINMAX /LD /I. (Join-Path $root 'desktop/host.cpp') (Join-Path $root 'desktop/shell.cpp') (Join-Path $root 'desktop/frame.cpp') /link /OUT:CCFrontstageNative.dll /INCREMENTAL:NO /Brepro /DYNAMICBASE /NXCOMPAT brand.res WebView2LoaderStatic.lib user32.lib shell32.lib ole32.lib oleaut32.lib propsys.lib shlwapi.lib comdlg32.lib urlmon.lib version.lib advapi32.lib dwmapi.lib gdi32.lib gdiplus.lib winmm.lib
    if ($LASTEXITCODE -ne 0) {throw 'Native desktop build failed.'}
} finally {Pop-Location}
