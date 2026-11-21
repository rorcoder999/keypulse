# KeyPulse helper: reports the song Windows is playing (any app that shows in the volume/media flyout)
# and saves its cover art. One JSON line per change on stdout. Started hidden by keypulse.py.
param([string]$OutDir = $PSScriptRoot, [double]$Interval = 1.0)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); [void]$task.Wait(5000); $task.Result }
[void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType = WindowsRuntime]
[void][Windows.Storage.Streams.IRandomAccessStreamWithContentType, Windows.Storage.Streams, ContentType = WindowsRuntime]
$T_MGR = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]
$T_PROPS = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]
$T_STREAM = [Windows.Storage.Streams.IRandomAccessStreamWithContentType]
$AS_STREAM = [System.IO.WindowsRuntimeStreamExtensions].GetMethod('AsStreamForRead', [Type[]]@([Windows.Storage.Streams.IInputStream]))
$mgr = Await ($T_MGR::RequestAsync()) $T_MGR
$last = ''
$script:artKey = $null; $script:lastKey = $null; $script:artTries = 0; $script:artPath = ''
$n = 0
while ($true) {
    try {
        $sessions = @($mgr.GetSessions())
        $s = $sessions | Where-Object { $_.GetPlaybackInfo().PlaybackStatus -eq 'Playing' } | Select-Object -First 1
        if (-not $s) { $s = $mgr.GetCurrentSession() }
        $out = @{ playing = $false; app = ''; title = ''; artist = ''; art = '' }
        if ($s) {
            $out.playing = ($s.GetPlaybackInfo().PlaybackStatus -eq 'Playing')
            $out.app = $s.SourceAppUserModelId
            $m = Await ($s.TryGetMediaPropertiesAsync()) $T_PROPS
            $out.title = $m.Title
            $out.artist = $m.Artist
            $key = "$($out.app)|$($out.title)|$($out.artist)"
            if ($key -ne $script:artKey -and $script:artTries -lt 5) {
                $script:artTries++
                $script:artPath = ''
                if ($m.Thumbnail) {
                    $ras = Await ($m.Thumbnail.OpenReadAsync()) $T_STREAM
                    $src = $AS_STREAM.Invoke($null, @($ras))          # WinRT stream -> .NET stream
                    $ms = New-Object System.IO.MemoryStream
                    $src.CopyTo($ms); $src.Dispose()
                    $n = ($n + 1) % 4
                    $path = Join-Path $OutDir "albumart_$n.img"
                    [System.IO.File]::WriteAllBytes($path, $ms.ToArray())
                    $script:artPath = $path
                }
                $script:artKey = $key; $script:artTries = 0      # done (with or without a cover)
            }
            if ($key -ne $script:lastKey) { $script:lastKey = $key; $script:artTries = 0 }
            $out.art = $script:artPath
        }
        $line = $out | ConvertTo-Json -Compress
        if ($line -ne $last) { [Console]::Out.WriteLine($line); [Console]::Out.Flush(); $last = $line }
    } catch {
        [Console]::Out.WriteLine((@{ error = "$($_.Exception.Message)" } | ConvertTo-Json -Compress)); [Console]::Out.Flush()
        Start-Sleep -Seconds 2
        try { $mgr = Await ($T_MGR::RequestAsync()) $T_MGR } catch {}
    }
    Start-Sleep -Milliseconds ([int]($Interval * 1000))
}
