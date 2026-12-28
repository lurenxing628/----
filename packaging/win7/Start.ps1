#Requires -Version 2.0
# ASCII source; the outer portable launcher selects between formal and sample data roots.
param([ValidateSet('Start','SampleOn','SampleOff')][string]$Mode='Start')
$script:ApsSelectionClock=[Diagnostics.Stopwatch]::StartNew()
$script:ApsSelectionStartedUtc=[DateTime]::UtcNow
$ErrorActionPreference='Stop'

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

function Stop-ApsApplication([string]$Directory,[string]$DataRoot){
 if(-not [IO.File]::Exists((Join-Path $Directory 'aps-portable.txt'))){
  throw ('Portable marker aps-portable.txt is missing: '+$Directory)
 }
 $logDir=Join-Path $DataRoot 'logs'
 $code=Invoke-ApsProgram $Directory ('--runtime-stop "'+$logDir+'" --stop-aps-chrome')
 if($code -ne 0){throw ('APS could not stop normally. The selected context was not changed. Exit code: '+$code)}
}

function Read-ApsSampleState([string]$DataRoot){
 $report=Join-Path $DataRoot 'sample-acceptance.json'
 if(-not [IO.File]::Exists($report)){return ''}
 try{
  $result=Read-ApsJson ([IO.File]::ReadAllText($report,[Text.Encoding]::UTF8))
  $state=[string](Get-ApsValue $result 'state')
  if(-not $state){throw 'The sample result has no state.'}
  return $state
 }catch{throw ('Sample result could not be read. Keep the report and use SampleOff.cmd to return: '+$report)}
}

function Assert-ApsSampleStateAllowed([string]$DataRoot){
 $state=Read-ApsSampleState $DataRoot
 if($state -and $state -ne 'complete'){
  throw ('Sample state: '+$state+'. Its progress/result is preserved at '+
   (Join-Path $DataRoot 'sample-acceptance.json')+'. Use SampleOff.cmd to return to your original data.')
 }
 return $state
}

function Start-ApsSelectedApplication([string]$Directory,[string]$DataRoot,[bool]$Sample,[string]$SampleState=''){
 $code=Invoke-ApsLauncher $Directory $script:ApsSelectionClock $script:ApsSelectionStartedUtc $DataRoot $Sample
 if($code -ne 0){return $code}
 if($Sample -and $SampleState -ne 'complete'){
  Write-Host 'Creating and scheduling the independent complex sample. Please wait...'
  $code=Invoke-ApsProgram $Directory ('--sample-inject --data-root "'+$DataRoot+'" --sample-mode')
  if($code -ne 0){throw ('Sample injection failed. Its report is preserved. Use SampleOff.cmd to return. Exit code: '+$code)}
  if((Read-ApsSampleState $DataRoot) -ne 'complete'){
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
  $formal=Join-Path $root 'APS_Portable'
  $formalData=Join-Path $formal 'user-data'
  $sampleData=Join-Path (Join-Path $root 'sample-context') 'user-data'
  if(-not $LauncherLoaded){
   . (Join-Path $formal 'aps-launcher.ps1')
  }
  $switchFile=Join-Path $root 'sample-enabled.txt'
  $sample=[IO.File]::Exists($switchFile)
  if($Selection -eq 'SampleOn'){
   if($sample){
    $sampleState=Assert-ApsSampleStateAllowed $sampleData
    return (Start-ApsSelectedApplication $formal $sampleData $true $sampleState)
   }
   if(-not [IO.File]::Exists((Join-Path $formal 'aps-portable.txt'))){
    throw ('Portable marker aps-portable.txt is missing: '+$formal)
   }
   [void](Get-ApsProgram $formal)
   $sampleState=Assert-ApsSampleStateAllowed $sampleData
   Stop-ApsApplication $formal $formalData
   [IO.File]::WriteAllText($switchFile,"enabled`r`n",[Text.Encoding]::ASCII)
   return (Start-ApsSelectedApplication $formal $sampleData $true $sampleState)
  }
  if($Selection -eq 'SampleOff'){
   if(-not $sample){return (Start-ApsSelectedApplication $formal $formalData $false '')}
   Stop-ApsApplication $formal $sampleData
   [IO.File]::Delete($switchFile)
   return (Start-ApsSelectedApplication $formal $formalData $false '')
  }
  if($sample){
   $sampleState=Assert-ApsSampleStateAllowed $sampleData
   return (Start-ApsSelectedApplication $formal $sampleData $true $sampleState)
  }
  return (Start-ApsSelectedApplication $formal $formalData $false '')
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
