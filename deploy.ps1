#requires -Version 7
<#
.SYNOPSIS
  Builds and (re)deploys octopus-influx on the Unraid server over SSH.
.EXAMPLE
  ./deploy.ps1 -Server root@tower -InfluxUrl http://tower:8086 -OctopusApiKey sk_live_xxx -AccountNumber A-1234ABCD -BackfillFrom 2025-01-01T00:00:00Z
#>
param(
    [Parameter(Mandatory)] [string] $OctopusApiKey,
    [Parameter(Mandatory)] [string] $AccountNumber,
    [string] $BackfillFrom = '',
    [Parameter(Mandatory)] [string] $Server,
    [Parameter(Mandatory)] [string] $InfluxUrl,
    [string] $InfluxDatabase = 'octopus',
    [string] $GasMeterUnits = 'm3',
    [string] $GasCalorificValue = '39.5'
)
$ErrorActionPreference = 'Stop'
$src = $PSScriptRoot
$stage = Join-Path ([IO.Path]::GetTempPath()) "octopus-influx-deploy"
Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory $stage | Out-Null
try {
    Copy-Item "$src/octopus_influx.py", "$src/Dockerfile" $stage

    # Fill the Unraid template so the container is editable from the Docker tab afterwards.
    $values = @{
        OCTOPUS_API_KEY = $OctopusApiKey; OCTOPUS_ACCOUNT_NUMBER = $AccountNumber; INFLUX_URL = $InfluxUrl
        INFLUX_VERSION = '1'; INFLUX_DATABASE = $InfluxDatabase; BACKFILL_FROM = $BackfillFrom; GAS_METER_UNITS = $GasMeterUnits; GAS_CALORIFIC_VALUE = $GasCalorificValue
    }
    $templatePath = @("$src/unraid/my-octopus-influx.xml", "$src/my-octopus-influx.xml") | Where-Object { Test-Path $_ } | Select-Object -First 1
    [xml] $template = Get-Content $templatePath -Raw
    $envLines = foreach ($config in $template.Container.Config) {
        $value = if ($values.ContainsKey($config.Target)) { $values[$config.Target] } else { $config.Default }
        $config.InnerText = $value
        if ($value) { "$($config.Target)=$value" }
    }
    $template.Save("$stage/my-octopus-influx.xml")
    [IO.File]::WriteAllText("$stage/octopus.env", ($envLines -join "`n") + "`n")

    $remote = @(
        'set -e'
        'D=/mnt/user/appdata/octopus-influx'
        'mkdir -p $D && tar -xf - -C $D && chmod 600 $D/octopus.env'
        'cp $D/my-octopus-influx.xml /boot/config/plugins/dockerMan/templates-user/my-octopus-influx.xml'
        'docker build -q -t gogglebox666/octopus-influx:latest $D'
        'docker rm -f octopus-influx >/dev/null 2>&1 || true'
        'docker run -d --name octopus-influx --restart unless-stopped --net bridge -l net.unraid.docker.managed=dockerman --env-file $D/octopus.env gogglebox666/octopus-influx:latest'
        'sleep 30; docker ps --filter name=octopus-influx --format ''{{.Names}} {{.Status}}''; docker logs octopus-influx 2>&1 | tail -n 20'
    ) -join '; '
    & $env:ComSpec /c "tar -cf - -C `"$stage`" . | ssh -o StrictHostKeyChecking=accept-new $Server `"$remote`""
    if ($LASTEXITCODE) { throw "Deployment failed (exit $LASTEXITCODE)" }
}
finally {
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
}
