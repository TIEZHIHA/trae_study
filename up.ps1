# One-click start (Windows): local mode by default, -Docker for containers
param([switch]$Docker)
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

function Wait-Health([int]$tries = 40) {
    for ($i = 0; $i -lt $tries; $i++) {
        try {
            $r = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 3
            if ($r.status -eq "ok") {
                Write-Host "[up] ready nodes=$($r.components.graph.nodes) questions=$($r.questions)"
                return $true
            }
        } catch { Start-Sleep -Seconds 1 }
    }
    Write-Host "[up] health check timeout"
    return $false
}

function Ensure-Model {
    try {
        $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11435/api/tags" -TimeoutSec 5
        if ($tags.models.name -contains "qwen3-embedding:0.6b") { return }
    } catch {}
    Write-Host "[up] pulling qwen3-embedding:0.6b (first run, ~610MB)"
    try {
        Invoke-RestMethod -Uri "http://127.0.0.1:11435/api/pull" -Method Post `
            -ContentType "application/json" `
            -Body '{"model":"qwen3-embedding:0.6b","stream":false}' -TimeoutSec 1800 | Out-Null
        Write-Host "[up] embedding model ready"
    } catch {
        Write-Host "[up] model pull skipped: $($_.Exception.Message)"
    }
}

function Ensure-Rag {
    try {
        $s = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/rag/status" -TimeoutSec 5
        if ($s.chunks -gt 0) { Write-Host "[up] RAG chunks=$($s.chunks) store=$($s.store)"; return }
        if (-not $s.embed.available) { Write-Host "[up] RAG skipped: embedding unavailable"; return }
        Write-Host "[up] RAG index empty, ingesting (first run may take minutes)"
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:8000/admin/rag/ingest" -Method Post `
            -ContentType "application/json" -Body "{}" -TimeoutSec 1800
        Write-Host "[up] RAG added=$($r.added) points=$($r.points) store=$($r.store)"
    } catch {
        Write-Host "[up] RAG ingest skipped: $($_.Exception.Message)"
    }
}

if ($Docker) {
    Write-Host "[up] docker compose up -d --wait"
    docker compose up -d --wait
    if ($LASTEXITCODE -ne 0) { Write-Host "[up] docker compose failed"; exit 1 }
    if (-not (Wait-Health 90)) { exit 1 }
    Ensure-Model
} else {
    py -3 -c "import fastapi, uvicorn, torch" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[up] installing dependencies"
        py -3 -m pip install -r requirements.txt
        if ($LASTEXITCODE -ne 0) { exit 1 }
    }
    if (-not (Test-Path "models\medical_ner_cls\best_model.pt")) {
        Write-Host "[up] model missing, training first (~1 min)"
        py -3 -m models.train --ner-epochs 12 --intent-epochs 10
        if ($LASTEXITCODE -ne 0) { Write-Host "[up] training failed, fallback to rules" }
    }
    $proc = Start-Process -FilePath "py" -ArgumentList "-3", "GUI.py" `
        -WorkingDirectory $root -PassThru -WindowStyle Hidden
    Write-Host "[up] GUI.py PID=$($proc.Id)"
    if (-not (Wait-Health)) { exit 1 }
}

Write-Host "[up] OK  http://127.0.0.1:8000"
Ensure-Rag
exit 0
