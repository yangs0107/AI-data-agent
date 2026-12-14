param([int]$Port=8765,[string]$Model,[switch]$OpenBrowser,[switch]$PrepareOnly,[switch]$Stop)
$ErrorActionPreference='Stop'
$entry=Join-Path $PSScriptRoot 'start.py'
$prefix=$null
if($env:CONDA_PREFIX -and (Split-Path -Leaf $env:CONDA_PREFIX) -eq 'codex_demo1'){
    $prefix=$env:CONDA_PREFIX
} else {
    $conda=Get-Command conda.exe -ErrorAction SilentlyContinue
    if($conda){
        $locations=(& $conda.Source env list --json | Out-String | ConvertFrom-Json).envs
    } else {
        $registry=Join-Path $env:USERPROFILE '.conda/environments.txt'
        $locations=if(Test-Path -LiteralPath $registry){Get-Content -LiteralPath $registry}
    }
    $prefix=@($locations | Where-Object {$_ -and (Split-Path -Leaf $_) -eq 'codex_demo1' -and (Test-Path -LiteralPath (Join-Path $_ 'conda-meta/history'))}) | Select-Object -First 1
}
if(-not $prefix){throw 'Conda environment codex_demo1 is missing. Run conda env create -f environment.yml, then install requirements.txt in that environment.'}
$exe=Join-Path $prefix 'python.exe'
if(-not (Test-Path -LiteralPath (Join-Path $prefix 'conda-meta/history'))){throw 'Invalid Conda prefix.'}
$env:PATH=($prefix+';'+(Join-Path $prefix 'Library/bin')+';'+(Join-Path $prefix 'Scripts')+';'+$env:PATH)
$env:CONDA_PREFIX=$prefix
$env:CONDA_DEFAULT_ENV='codex_demo1'
$opts=@('--port',[string]$Port)
if($Model){$opts+=@('--model',$Model)}
if($OpenBrowser){$opts+='--open-browser'}
if($PrepareOnly){$opts+='--prepare-only'}
if($Stop){$opts+='--stop'}
& $exe -X utf8 $entry @opts
exit $LASTEXITCODE
