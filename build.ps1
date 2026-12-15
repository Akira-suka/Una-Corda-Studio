param([string]$AsioSdk = $env:ASIO_SDK_ROOT, [switch]$Check)
$ErrorActionPreference = 'Stop'
if (-not $AsioSdk) {
    throw 'Set ASIO_SDK_ROOT or pass -AsioSdk to build the Windows audio engine.'
}
$include = @($AsioSdk, (Join-Path $AsioSdk 'common')) |
    Where-Object { (Test-Path (Join-Path $_ 'iasiodrv.h')) -and (Test-Path (Join-Path $_ 'asio.h')) } |
    Select-Object -First 1
if (-not $include) { throw 'Set ASIO_SDK_ROOT to the local Steinberg ASIO SDK directory.' }
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'native\steinberg\vst3_c_api.h'))) {
    throw 'Provide native\steinberg\vst3_c_api.h from the Steinberg VST3 C API. See README.md.'
}
$compiler = (Get-Command g++ -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$native = Join-Path $PSScriptRoot 'native'
function Build-NativeLibrary([string]$Name, [string[]]$CompilerArgs) {
    $target = Join-Path $native ($Name + '.dll')
    $temporary = Join-Path $native ($Name + '-' + [guid]::NewGuid().ToString('N') + '.dll')
    try {
        & $compiler -std=c++17 -s -Wall -Wextra -shared -static @CompilerArgs -o $temporary
        if ($LASTEXITCODE -ne 0) { throw "Build of $Name failed: $LASTEXITCODE" }
        if ([IO.File]::Exists($target)) {
            [IO.File]::Replace($temporary, $target, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $target)
        }
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
    }
    Write-Output "Built $target"
}
Build-NativeLibrary 'unacorda' @('-O2', '-DNOMINMAX', '-DUNICODE', '-D_UNICODE', '-D_WIN32_WINNT=0x0A00',
    '-I', $include, (Join-Path $native 'live.cpp'), (Join-Path $native 'wasapi.cpp'), (Join-Path $native 'synth.cpp'), (Join-Path $native 'vst3_host.cpp'),
    '-lwinmm', '-lole32', '-luuid', '-ladvapi32', '-luser32', '-lgdi32', '-pthread')
Build-NativeLibrary 'ink_blend' @('-O3', (Join-Path $native 'ink_blend.cpp'))
# Keep Direct2D out of both the audio engine and the CPU renderer.
try {
    Build-NativeLibrary 'ink_gpu' @('-O2', (Join-Path $native 'ink_gpu.cpp'), '-ld2d1', '-luser32', '-lgdi32')
} catch {
    if ($Check) { throw }
    Write-Warning "Optional GPU build failed. CPU rendering remains available. $_"
}
if ($Check) {
    $test = Join-Path ([IO.Path]::GetTempPath()) ('una-corda-live-' + [guid]::NewGuid().ToString('N') + '.exe')
    try {
        & $compiler -std=c++17 -O2 -static -DNOMINMAX -I $include (Join-Path $PSScriptRoot 'tests\test_live.cpp') (Join-Path $native 'wasapi.cpp') -o $test -lwinmm -lole32 -luuid -ladvapi32 -luser32 -pthread
        if ($LASTEXITCODE -ne 0) { throw 'Live callback test build failed.' }
        & $test
        if ($LASTEXITCODE -ne 0) { throw 'Live callback test failed.' }
        Push-Location $PSScriptRoot
        try {
            & python -m unittest discover -s tests -v
            if ($LASTEXITCODE -ne 0) { throw 'MIDI document tests failed.' }
        } finally { Pop-Location }
    } finally {
        if (Test-Path -LiteralPath $test) { Remove-Item -LiteralPath $test }
    }
}
