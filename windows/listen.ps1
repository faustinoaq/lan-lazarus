$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$conns = @(Get-NetTCPConnection -State Listen)
$ids = $conns.OwningProcess | Sort-Object -Unique
$procs = @{}
if ($ids) {
  Get-CimInstance Win32_Process -Filter (($ids | ForEach-Object { "ProcessId=$_" }) -join ' OR ') |
    ForEach-Object { $procs[[int]$_.ProcessId] = $_ }
}
$rows = foreach ($c in $conns) {
  $p = $procs[[int]$c.OwningProcess]
  [pscustomobject]@{ addr = $c.LocalAddress; port = [int]$c.LocalPort; pid = [int]$c.OwningProcess; name = "$($p.Name)"; cmd = "$($p.CommandLine)" }
}
ConvertTo-Json -InputObject @($rows) -Compress
