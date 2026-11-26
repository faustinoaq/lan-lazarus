param([string]$IconDir)
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Drawing
$sh = New-Object -ComObject WScript.Shell
New-Item -ItemType Directory -Force $IconDir | Out-Null
$md5 = [Security.Cryptography.MD5]::Create()
$dirs = @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('CommonDesktopDirectory'))

$out = foreach ($d in $dirs) {
  Get-ChildItem -LiteralPath $d -Force | Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::Hidden) } | ForEach-Object {
    $f = $_; $target = ''; $arg = ''; $iconSrc = $f.FullName
    $ext = $f.Extension.ToLower()
    if ($ext -eq '.lnk') {
      $l = $sh.CreateShortcut($f.FullName); $target = $l.TargetPath; $arg = $l.Arguments
      $loc = ($l.IconLocation -split ',')[0]
      if ($loc -and (Test-Path -LiteralPath $loc)) { $iconSrc = $loc }
      elseif ($target -and (Test-Path -LiteralPath $target -PathType Leaf)) { $iconSrc = $target }
    } elseif ($ext -eq '.url') {
      $c = Get-Content -LiteralPath $f.FullName
      $target = (($c | Where-Object { $_ -like 'URL=*' }) -replace '^URL=', '') | Select-Object -First 1
      $ic = (($c | Where-Object { $_ -like 'IconFile=*' }) -replace '^IconFile=', '') | Select-Object -First 1
      if ($ic -and (Test-Path -LiteralPath $ic)) { $iconSrc = $ic }
    }
    $id = ([BitConverter]::ToString($md5.ComputeHash([Text.Encoding]::UTF8.GetBytes($f.FullName)))).Replace('-', '').Substring(0, 16)
    $png = Join-Path $IconDir "$id.png"
    if (-not $f.PSIsContainer -and -not (Test-Path $png)) {
      try {
        if ($iconSrc -like '*.ico') { $ico = New-Object System.Drawing.Icon($iconSrc, 48, 48) }
        else { $ico = [System.Drawing.Icon]::ExtractAssociatedIcon($iconSrc) }
        $bmp = $ico.ToBitmap(); $bmp.Save($png, [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose(); $ico.Dispose()
      } catch {}
    }
    [pscustomobject]@{
      id = $id; name = $f.BaseName; file = $f.FullName; ext = $ext; dir = [bool]$f.PSIsContainer
      target = "$target"; args = "$arg"; icon = [bool](Test-Path $png)
    }
  }
}
ConvertTo-Json -InputObject @($out) -Compress -Depth 3
