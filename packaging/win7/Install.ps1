#Requires -Version 2.0
# ASCII source; supported on the original Win7 PowerShell 2.0 environment.
param([string]$Destination='',[switch]$VerifyOnly,[switch]$NoOpen)
$ErrorActionPreference='Stop'
$root=[IO.Path]::GetDirectoryName($MyInvocation.MyCommand.Path)
$forbiddenRoots=@('user-data','sample-context','db','logs','backups','chrome109_profile')
function Child([string]$Parent,[string]$Relative){
 if([IO.Path]::IsPathRooted($Relative) -or $Relative.Contains(':') -or ($Relative -split '[/\\]') -contains '..'){throw 'Unsafe package path'}
 $result=[IO.Path]::GetFullPath((Join-Path $Parent $Relative))
 if(-not $result.StartsWith(([IO.Path]::GetFullPath($Parent).TrimEnd('\')+'\'),[StringComparison]::OrdinalIgnoreCase)){throw 'Package path escaped its root'}
 return $result
}
function IsForbiddenRel([string]$Rel){
 $lower=$Rel.ToLowerInvariant().TrimEnd('/')
 if(-not $lower){return $false}
 $firstSeg=($lower -split '/')[0]
 foreach($bad in $forbiddenRoots){if($firstSeg -eq $bad){return $true}}
 if(($lower -eq 'tools/chrome109/user data') -or $lower.StartsWith('tools/chrome109/user data/')){return $true}
 if(($lower -eq 'tools/chrome109/default') -or $lower.StartsWith('tools/chrome109/default/')){return $true}
 return $false
}
function Check([string]$File,[long]$Length){
 $item=Get-Item -LiteralPath $File -Force -ErrorAction SilentlyContinue
 if(($null -eq $item) -or $item.PSIsContainer){throw ('Missing file: '+$File)}
 if($item.Length -ne $Length){throw ('File is incomplete: '+$File)}
}
function ReadCsv([string]$File){return @([IO.File]::ReadAllText($File,[Text.Encoding]::UTF8)|ConvertFrom-Csv)}
function AssertNo7zWarnings([object[]]$Lines,[string]$Context){
 foreach($raw in $Lines){
  $s=([string]$raw).Trim()
  if($s -match '^(?i)(WARNINGS:|Archives with Warnings:|There are data after the end of archive|Tail Size =)'){throw ($Context+': '+$s)}
 }
}
function Join-ApsArchiveParts([string[]]$PartFiles,[string]$TargetZip,[long]$ExpectedBytes){
 $buf=New-Object byte[] 1048576
 [long]$written=0
 $out=New-Object IO.FileStream($TargetZip,[IO.FileMode]::Create,[IO.FileAccess]::Write,[IO.FileShare]::None)
 try{
  foreach($partFile in $PartFiles){
   $in=New-Object IO.FileStream($partFile,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
   try{
    while(($n=$in.Read($buf,0,$buf.Length)) -gt 0){
     $out.Write($buf,0,$n)
     $written+=$n
    }
   }finally{$in.Close()}
  }
 }finally{$out.Close()}
 if($written -ne $ExpectedBytes){throw ('Combined archive size mismatch: expected '+$ExpectedBytes+', got '+$written)}
 Check $TargetZip $ExpectedBytes
}
function Test-ApsSqliteMagic([string]$Path){
 $expected=[byte[]]@(83,81,76,105,116,101,32,102,111,114,109,97,116,32,51,0)
 $fs=$null
 try{
  $fs=New-Object IO.FileStream($Path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite)
  if($fs.Length -lt 100){return $false}
  $head=New-Object byte[] 16
  $read=0
  while($read -lt 16){
   $n=$fs.Read($head,$read,16-$read)
   if($n -le 0){return $false}
   $read+=$n
  }
  for($i=0;$i -lt 16;$i++){if($head[$i] -ne $expected[$i]){return $false}}
  return $true
 }catch{
  return $false
 }finally{
  if($null -ne $fs){$fs.Close()}
 }
}
try{
 $machine=Get-WmiObject Win32_OperatingSystem
 if([string]$machine.OSArchitecture -notmatch '64'){throw 'Windows x64 is required'}
 $version=[Version]$machine.Version
 if($version -lt [Version]'6.1' -or ($version -eq [Version]'6.1.7600')){throw 'Windows 7 SP1 x64 or newer is required'}
 if(-not $Destination){$Destination=Join-Path $root 'Application'}
 $Destination=[IO.Path]::GetFullPath($Destination)
 # Refuse existing targets before writing or extracting anything into them.
 if(-not $VerifyOnly -and (Test-Path -LiteralPath $Destination)){throw ('Destination already exists; choose a NEW folder. Existing data was not changed: '+$Destination)}
 $support=ReadCsv (Join-Path $root 'support.csv')
 foreach($row in $support){Check (Child $root $row.Path) ([long]$row.Bytes)}
 $tool=Join-Path $root 'tools\7za.exe'
 $parts=ReadCsv (Join-Path $root 'parts.csv')
 if($parts.Count -eq 0){throw 'Package parts manifest is empty'}
 $files=ReadCsv (Join-Path $root 'files.csv')
 if($files.Count -eq 0){throw 'Application file manifest is empty'}
 $expectedFiles=@{}
 $batCount=0
 foreach($row in $files){
  $rel=([string]$row.Path).Replace('\','/')
  if(-not $rel -or [IO.Path]::IsPathRooted($rel) -or $rel.Contains(':')){throw ('Unsafe manifest path: '+$row.Path)}
  $segs=@($rel -split '/')
  foreach($seg in $segs){if(-not $seg -or $seg -eq '.' -or $seg -eq '..'){throw ('Unsafe manifest path: '+$row.Path)}}
  if(IsForbiddenRel $rel){throw ('Manifest contains forbidden runtime data: '+$row.Path)}
  if($expectedFiles.ContainsKey($rel)){throw ('Duplicate manifest entry: '+$row.Path)}
  $size=[long]$row.Bytes
  if($size -lt 0){throw ('Invalid manifest file size: '+$row.Path)}
  $expectedFiles[$rel]=$size
  if(($segs.Count -eq 1) -and $rel.EndsWith('.bat',[StringComparison]::OrdinalIgnoreCase)){
   if($size -le 0){throw ('Launcher manifest entry is empty: '+$row.Path)}
   $batCount++
  }
 }
 foreach($req in @('aps-portable.txt','schema.sql','aps-launcher.ps1')){
  if((-not $expectedFiles.ContainsKey($req)) -or ($expectedFiles[$req] -le 0)){throw ('Manifest missing required portable file: '+$req)}
 }
 if($batCount -ne 1){throw 'Manifest must contain exactly one top-level launcher .bat file'}
 $missingAny=$false
 [long]$expectedTotalBytes=0
 foreach($part in $parts){
  [long]$partBytes=[long]$part.Bytes
  if($partBytes -le 0){throw ('Invalid package part size: '+$part.Path)}
  $expectedTotalBytes+=$partBytes
  $piece=Child $root $part.Path
  if(Test-Path -LiteralPath $piece){Check $piece $partBytes}
  else{$missingAny=$true}
 }
 $searchDirs=@($root)
 $rootParent=[IO.Path]::GetDirectoryName($root)
 if($rootParent){$searchDirs+=$rootParent}
 $volumeStage=$null
 $copiedBackups=@()
 try{
  if($missingAny -or ($parts.Count -gt 1)){
   $volumeStage=Join-Path ([IO.Path]::GetTempPath()) ('aps_v.'+[Guid]::NewGuid().ToString('N').Substring(0,8))
   New-Item -ItemType Directory -Path $volumeStage -Force|Out-Null
  }
  $partFiles=@()
  foreach($part in $parts){
   [long]$partBytes=[long]$part.Bytes
   $existingPiece=Child $root $part.Path
   if(Test-Path -LiteralPath $existingPiece){
    $partFiles+=$existingPiece
   }else{
    if(-not $part.Zip){throw ('Missing first package part: '+$part.Path)}
    $zip=$null
    foreach($directory in $searchDirs){
     $candidate=Child $directory $part.Zip
     if(Test-Path -LiteralPath $candidate){$zip=$candidate;break}
    }
    if(-not $zip){throw ('Put ALL ZIP packages together, then run Install.cmd again. Missing: '+$part.Zip)}
    Check $zip ([long]$part.ZipBytes)
    $partOut=@(& $tool x $zip $part.Path ('-o'+$volumeStage) -aos -y -bsp0)
    if($LASTEXITCODE -ne 0){throw 'Could not read the additional ZIP package'}
    AssertNo7zWarnings $partOut 'Additional ZIP package warning'
    $stagedPiece=Child $volumeStage $part.Path
    Check $stagedPiece $partBytes
    $partFiles+=$stagedPiece
   }
  }
  if($partFiles.Count -eq 1){
   $combinedZip=$partFiles[0]
   Check $combinedZip $expectedTotalBytes
  }else{
   $combinedZip=Join-Path $volumeStage 'APS_Portable.zip'
   Join-ApsArchiveParts $partFiles $combinedZip $expectedTotalBytes
  }
  if($VerifyOnly){
   $testOut=@(& $tool t $combinedZip -bsp0)
   if($LASTEXITCODE -ne 0){throw 'Compressed payload integrity check failed'}
   AssertNo7zWarnings $testOut 'Compressed payload integrity warning'
   Write-Output 'PASS: all package parts, compressed payload and manifest verified.'
  }else{
   $destBase=$Destination.TrimEnd('\')
   $stagingParent=[IO.Path]::GetDirectoryName($destBase)
   if(-not $stagingParent){throw ('Invalid destination directory: '+$Destination)}
   $staging=Join-Path $stagingParent ('_i.'+[Guid]::NewGuid().ToString('N').Substring(0,8))
   if(-not(Test-Path -LiteralPath $stagingParent)){New-Item -ItemType Directory -Path $stagingParent -Force|Out-Null}
   $moved=$false
   try{
    Write-Output ('Extracting the complete offline application to: '+$Destination)
    $extractOut=@(& $tool x $combinedZip ('-o'+$staging) -aos -y -bsp0)
    if($LASTEXITCODE -ne 0){throw 'Extraction failed; original user data was not modified'}
    AssertNo7zWarnings $extractOut 'Archive warning; original user data was not modified'
    $app=Child $staging 'APS_Portable'
    $appItem=Get-Item -LiteralPath $app -Force -ErrorAction SilentlyContinue
    if(($null -eq $appItem) -or (-not $appItem.PSIsContainer)){throw 'Missing extracted application directory'}
    $prefixLen=$appItem.FullName.TrimEnd('\').Length
    $verifiedCount=0
    foreach($entry in @(Get-ChildItem -LiteralPath $app -Recurse -Force)){
     $rel=$entry.FullName.Substring($prefixLen).TrimStart('\','/').Replace('\','/')
     if($entry.PSIsContainer){
      if(IsForbiddenRel $rel){throw ('A new package must not contain runtime directory: '+$rel)}
     }else{
      if(-not $expectedFiles.ContainsKey($rel)){throw ('Unexpected application file: '+$rel)}
      if($entry.Length -ne $expectedFiles[$rel]){throw ('File is incomplete: '+$entry.FullName)}
      $verifiedCount++
     }
    }
    if($verifiedCount -ne $expectedFiles.Count){throw 'Extracted application files do not match files.csv'}
    foreach($name in @('Start.cmd','Start.ps1','SampleOn.cmd','SampleOff.cmd')){Copy-Item -LiteralPath (Join-Path $root $name) -Destination (Join-Path $staging $name)}
    $seenBackups=@{}
    $backupTargetDir=Join-Path (Join-Path $app 'user-data') 'backups'
    foreach($dir in $searchDirs){
     if(-not (Test-Path -LiteralPath $dir)){continue}
     foreach($candidate in @(Get-ChildItem -LiteralPath $dir -Filter 'aps_backup_*.db' -ErrorAction SilentlyContinue)){
      if(($null -eq $candidate) -or $candidate.PSIsContainer){continue}
      $key=$candidate.Name.ToLowerInvariant()
      if($seenBackups.ContainsKey($key)){continue}
      if(-not (Test-ApsSqliteMagic $candidate.FullName)){continue}
      if(-not (Test-Path -LiteralPath $backupTargetDir)){New-Item -ItemType Directory -Path $backupTargetDir -Force|Out-Null}
      $destBackup=Child $backupTargetDir $candidate.Name
      Copy-Item -LiteralPath $candidate.FullName -Destination $destBackup -Force
      Check $destBackup $candidate.Length
      $seenBackups[$key]=$true
      $copiedBackups+=$candidate.Name
     }
    }
    [IO.Directory]::Move($staging,$Destination)
    $moved=$true
   }finally{
    if((-not $moved) -and (Test-Path -LiteralPath $staging)){
     try{Remove-Item -LiteralPath $staging -Recurse -Force}catch{Write-Warning ('Cleanup warning: '+$_.Exception.Message)}
    }
   }
  }
 }finally{
  if($volumeStage -and (Test-Path -LiteralPath $volumeStage)){
   try{Remove-Item -LiteralPath $volumeStage -Recurse -Force}catch{Write-Warning ('Cleanup warning: '+$_.Exception.Message)}
  }
 }
 if($VerifyOnly){exit 0}
 Write-Output ('SUCCESS: '+$files.Count+' files verified. Double-click Application\Start.cmd to use APS.')
 if($copiedBackups.Count -gt 0){
  Write-Output ('Bundled backup(s) copied to APS_Portable\user-data\backups: '+($copiedBackups -join ', '))
  Write-Output 'To load a bundled backup, open System Management -> Backup & Restore after launch.'
 }
 Write-Output 'No Python, browser installation, internet download or administrator installation is needed.'
 if(-not $NoOpen){
  try{Start-Process -FilePath 'explorer.exe' -ArgumentList ('"'+$Destination+'"')}
  catch{Write-Warning ('Installation succeeded, but could not open Explorer: '+$_.Exception.Message)}
 }
 exit 0
}catch{
 Write-Host ('ERROR: '+$_.Exception.Message) -ForegroundColor Red
 Write-Host 'Existing application folders and business data have not been overwritten.'
 exit 1
}
