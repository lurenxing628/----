#Requires -Version 2.0
# ASCII source; the outer portable launcher selects an independent sample folder.
param([ValidateSet('Start','SampleOn','SampleOff')][string]$Mode='Start')
$script:ApsSelectionClock=[Diagnostics.Stopwatch]::StartNew()
$script:ApsSelectionStartedUtc=[DateTime]::UtcNow
$ErrorActionPreference='Stop'

function Get-ApsApplicationPath([string]$Root,[bool]$Sample){
 if($Sample){return (Join-Path $Root 'sample-context\APS_Portable')}
 return (Join-Path $Root 'APS_Portable')
}

function Get-ApsProgram([string]$Directory){
 $exe=Find-ApsExecutable $Directory
 if(-not $exe){throw ('APS executable is missing: '+$Directory)}
 return $exe
}

function Invoke-ApsProgram([string]$Directory,[string]$Arguments){
 $info=New-Object Diagnostics.ProcessStartInfo
 $info.FileName=Get-ApsProgram $Directory
 $info.Arguments=$Arguments
 $info.WorkingDirectory=$Directory
 $info.UseShellExecute=$false
 $info.CreateNoWindow=$true
 $process=[Diagnostics.Process]::Start($info)
 try{$process.WaitForExit();return $process.ExitCode}
 finally{$process.Dispose()}
}

function Stop-ApsApplication([string]$Directory){
 if(-not [IO.File]::Exists((Join-Path $Directory 'aps-portable.txt'))){
  throw ('Portable marker aps-portable.txt is missing: '+$Directory)
 }
 $code=Invoke-ApsProgram $Directory ('--runtime-stop "'+$Directory+'" --stop-aps-chrome')
 if($code -ne 0){throw ('APS could not stop normally. The selected context was not changed. Exit code: '+$code)}
}

function Copy-ApsSampleProgram([string]$Root){
 $source=Get-ApsApplicationPath $Root $false
 $sample=Get-ApsApplicationPath $Root $true
 $rows=@([IO.File]::ReadAllText((Join-Path $Root 'files.csv'),[Text.Encoding]::UTF8)|ConvertFrom-Csv)
 if($rows.Count -eq 0){throw 'The program file list is empty.'}
 foreach($row in $rows){
  $original=[IO.Path]::GetFullPath((Join-Path $source $row.Path))
  $target=[IO.Path]::GetFullPath((Join-Path $sample $row.Path))
  [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
  if(-not [IO.File]::Exists($target)){[IO.File]::Copy($original,$target,$false)}
 }
 [IO.File]::WriteAllText((Join-Path $sample 'aps-complex-sample.txt'),"complex sample`r`n",[Text.Encoding]::ASCII)
 return $sample
}

function Read-ApsSampleState([string]$Directory){
 $report=Join-Path $Directory 'user-data\sample-acceptance.json'
 if(-not [IO.File]::Exists($report)){return ''}
 try{
  $result=Read-ApsJson ([IO.File]::ReadAllText($report,[Text.Encoding]::UTF8))
  $state=[string](Get-ApsValue $result 'state')
  if(-not $state){throw 'The sample result has no state.'}
  return $state
 }catch{throw ('Sample result could not be read. Keep the report and use SampleOff.cmd to return: '+$report)}
}

function Start-ApsSelectedApplication([string]$Directory,[bool]$Sample){
 $state=''
 if($Sample){
  $state=Read-ApsSampleState $Directory
  if($state -and $state -ne 'complete'){
   throw ('Sample state: '+$state+'. Its progress/result is preserved at '+
    (Join-Path $Directory 'user-data\sample-acceptance.json')+'. Use SampleOff.cmd to return to your original data.')
  }
 }
 $code=Invoke-ApsLauncher $Directory $script:ApsSelectionClock $script:ApsSelectionStartedUtc
 if($code -ne 0){return $code}
 if($Sample -and $state -ne 'complete'){
  Write-Host 'Creating and scheduling the independent complex sample. Please wait...'
  $code=Invoke-ApsProgram $Directory '--sample-inject'
  if($code -ne 0){throw ('Sample injection failed. Its report is preserved. Use SampleOff.cmd to return. Exit code: '+$code)}
  if((Read-ApsSampleState $Directory) -ne 'complete'){
   throw 'Sample injection did not report completion. Use SampleOff.cmd to return.'
  }
  Write-Host 'Sample injection completed. Refresh the APS page to see the sample.'
 }
 return 0
}

function Enter-ApsSelectionLock([string]$LockPath,[int]$TimeoutMs){
 $wait=[Diagnostics.Stopwatch]::StartNew()
 while($true){
  try{
   return [IO.File]::Open($LockPath,[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
  }catch [IO.IOException]{
   $ex=$_.Exception
   if($ex -is [IO.DirectoryNotFoundException] -or $ex -is [IO.DriveNotFoundException] -or
      $ex -is [IO.FileNotFoundException] -or $ex -is [IO.PathTooLongException]){throw}
   $hr=[Runtime.InteropServices.Marshal]::GetHRForException($ex)
   if([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT){
    if($hr -ne -2147024864 -and $hr -ne -2147024863){throw}
   }elseif(-not [IO.File]::Exists($LockPath)){
    throw
   }
   if($wait.ElapsedMilliseconds -ge $TimeoutMs){
    throw ('Another APS start or sample switch is still in progress. Wait and try again. Lock: '+$LockPath)
   }
   Start-Sleep -Milliseconds 200
  }
 }
}

function Invoke-ApsSelection([string]$Root,[string]$Selection,[bool]$LauncherLoaded=$false){
 $selectionLock=$null
 try{
  $root=[IO.Path]::GetFullPath($Root)
  $selectionLock=Enter-ApsSelectionLock (Join-Path $root 'sample-selection.lock') 30000
  $formal=Get-ApsApplicationPath $root $false
  if(-not $LauncherLoaded){
   . (Join-Path $formal 'aps-launcher.ps1')
  }
  $switchFile=Join-Path $root 'sample-enabled.txt'
  $sample=[IO.File]::Exists($switchFile)
  $current=Get-ApsApplicationPath $root $sample
  if($Selection -eq 'SampleOn'){
   if($sample){return (Start-ApsSelectedApplication $current $true)}
   Stop-ApsApplication $current
   $target=Copy-ApsSampleProgram $root
   [IO.File]::WriteAllText($switchFile,"enabled`r`n",[Text.Encoding]::ASCII)
   $sample=$true
  }elseif($Selection -eq 'SampleOff'){
   if(-not $sample){return (Start-ApsSelectedApplication $current $false)}
   Stop-ApsApplication $current
   [IO.File]::Delete($switchFile)
   $target=$formal
   $sample=$false
  }else{$target=$current}
  return (Start-ApsSelectedApplication $target $sample)
 }catch{
  Write-Host ('ERROR: '+$_.Exception.Message) -ForegroundColor Red
  return 1
 }finally{
  if($null -ne $selectionLock){$selectionLock.Dispose()}
 }
}

if($MyInvocation.InvocationName -ne '.'){
 exit (Invoke-ApsSelection ([IO.Path]::GetDirectoryName($MyInvocation.MyCommand.Path)) $Mode)
}
