param([string]$Launcher,[string]$Root,[string]$Scenario)
$ErrorActionPreference='Stop'
. $Launcher
$script:Events=@()
$script:StopFails=$false
$script:Injection='complete'
$script:StartCode=0
$sampleData=Join-Path (Join-Path $Root 'sample-context') 'user-data'

if($Scenario -ne 'real-launcher-scope'){
 # Stub scenarios override Invoke-ApsLauncher, so load the JSON helpers from aps-launcher.ps1 first.
 . (Join-Path (Join-Path $Root 'APS_Portable') 'aps-launcher.ps1')

 function Stop-ApsApplication([string]$Directory,[string]$DataRoot){
  $script:Events+=('stop|'+$Directory+'|'+$DataRoot)
  if($script:StopFails){throw 'Controlled runtime stop failure.'}
 }

 function Invoke-ApsLauncher([string]$Directory,$Clock,$StartedUtc,[string]$DataRoot='',[bool]$Sample=$false){
  $script:Events+=('start|'+$Directory+'|'+$DataRoot+'|'+$Sample)
  return $script:StartCode
 }

 function Invoke-ApsProgram([string]$Directory,[string]$Arguments){
  $script:Events+=('inject|'+$Directory+'|'+$Arguments)
  $targetData=$sampleData
  if($Arguments -match '--data-root\s+"([^"]+)"'){$targetData=$Matches[1]}
  [void][IO.Directory]::CreateDirectory($targetData)
  if($script:Injection -eq 'absent'){return 0}
  [IO.File]::WriteAllText((Join-Path $targetData 'sample-acceptance.json'),
   ('{"state":"'+$script:Injection+'","committed":true}'),[Text.Encoding]::UTF8)
  if($script:Injection -eq 'failed'){return 7}
  return 0
 }
}

$codes=@()
switch($Scenario){
 'default' {$codes+=Invoke-ApsSelection $Root 'Start' $true}
 'enable-reopen-disable' {
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
  $codes+=Invoke-ApsSelection $Root 'Start' $true
  $codes+=Invoke-ApsSelection $Root 'SampleOff' $true
 }
 'enable-twice' {
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
 }
 'disable-when-off' {$codes+=Invoke-ApsSelection $Root 'SampleOff' $true}
 'pending-on' {
  [IO.File]::WriteAllText((Join-Path $Root 'sample-enabled.txt'),'enabled')
  [void][IO.Directory]::CreateDirectory($sampleData)
  [IO.File]::WriteAllText((Join-Path $sampleData 'sample-acceptance.json'),'{"state":"pending"}')
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
 }
 'failed-on-from-formal' {
  [void][IO.Directory]::CreateDirectory($sampleData)
  [IO.File]::WriteAllText((Join-Path $sampleData 'sample-acceptance.json'),'{"state":"failed","committed":true}')
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
 }
 'pending-on-from-formal' {
  [void][IO.Directory]::CreateDirectory($sampleData)
  [IO.File]::WriteAllText((Join-Path $sampleData 'sample-acceptance.json'),'{"state":"pending"}')
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
 }
 'stop-failed-on' {
  $script:StopFails=$true
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
 }
 'stop-failed-off' {
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
  $script:StopFails=$true
  $codes+=Invoke-ApsSelection $Root 'SampleOff' $true
 }
 'inject-failed-restore' {
  $script:Injection='failed'
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
  $codes+=Invoke-ApsSelection $Root 'Start' $true
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
  $codes+=Invoke-ApsSelection $Root 'SampleOff' $true
 }
 'inject-no-result-restore' {
  $script:Injection='absent'
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
  $codes+=Invoke-ApsSelection $Root 'SampleOff' $true
 }
 'invalid-result' {
  [IO.File]::WriteAllText((Join-Path $Root 'sample-enabled.txt'),'enabled')
  [void][IO.Directory]::CreateDirectory($sampleData)
  [IO.File]::WriteAllText((Join-Path $sampleData 'sample-acceptance.json'),'{"committed":true}')
  $codes+=Invoke-ApsSelection $Root 'Start' $true
 }
 'start-failed' {
  $script:StartCode=9
  $codes+=Invoke-ApsSelection $Root 'SampleOn' $true
 }
 'real-launcher-scope' {
  $codes+=Invoke-ApsSelection $Root 'Start'
  [IO.File]::WriteAllText((Join-Path $Root 'sample-enabled.txt'),'enabled')
  [void][IO.Directory]::CreateDirectory($sampleData)
  [IO.File]::WriteAllText((Join-Path $sampleData 'sample-acceptance.json'),'{"state":"pending"}')
  $codes+=Invoke-ApsSelection $Root 'Start'
 }
 'selection-lock-contention' {
  $lockPath=Join-Path ([IO.Path]::GetFullPath($Root)) 'sample-selection.lock'
  $holder=[IO.File]::Open($lockPath,[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
  try{
   try{
    $null=Enter-ApsSelectionLock $lockPath 250
    throw 'Expected selection lock timeout while lock is held'
   }catch{
    $script:Events+=('lock_blocked|'+$_.Exception.Message)
   }
  }finally{
   $holder.Close()
   $holder.Dispose()
  }
  $codes+=Invoke-ApsSelection $Root 'Start' $true
  $reacquired=[IO.File]::Open($lockPath,[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
  try{$script:Events+='lock_released'}finally{$reacquired.Close();$reacquired.Dispose()}
 }
 default {throw ('Unknown scenario: '+$Scenario)}
}
$result=@{codes=$codes;events=$script:Events;enabled=[IO.File]::Exists((Join-Path $Root 'sample-enabled.txt'))}
$result|ConvertTo-Json -Compress -Depth 5
