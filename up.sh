#!/usr/bin/env bash
# 一键启动（macOS / Linux）：./up.sh 或 ./up.sh --docker
set -euo pipefail
cd "$(dirname "$0")"

if [ "${1:-}" = "--docker" ]; then
  echo "[up] docker compose up -d --wait"
  docker compose up -d --wait
  if ! curl -sf http://127.0.0.1:11435/api/tags 2>/dev/null | grep -q "qwen3-embedding:0.6b"; then
    echo "[up] 拉取 qwen3-embedding:0.6b（首次约 610MB）"
    curl -sf -X POST http://127.0.0.1:11435/api/pull \
      -H "Content-Type: application/json" \
      -d '{"model":"qwen3-embedding:0.6b","stream":false}' >/dev/null \
      || echo "[up] 模型拉取失败，RAG 将跳过"
  fi
else
  if ! python3 -c "import fastapi, uvicorn, torch" 2>/dev/null; then
    echo "[up] 安装依赖"
    python3 -m pip install -r requirements.txt
  fi
  if [ ! -f "models/medical_ner_cls/best_model.pt" ]; then
    echo "[up] 未发现模型，先训练"
    python3 -m models.train --ner-epochs 12 --intent-epochs 10 || \
      echo "[up] 训练失败，将以规则版启动"
  fi
  mkdir -p logs
  nohup python3 GUI.py > logs/server.log 2>&1 &
  echo $! > .server.pid
  echo "[up] GUI.py PID=$(cat .server.pid)"
fi

for _ in $(seq 1 60); do
  if curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; then
    echo "[up] 服务就绪 http://127.0.0.1:8000"
    # RAG 首次启动自动灌库（embedding 不可用时跳过，不阻塞启动）
    chunks=$(curl -sf http://127.0.0.1:8000/api/rag/status 2>/dev/null \
      | python3 -c "import sys,json;print(json.load(sys.stdin).get('chunks',0))" 2>/dev/null || echo 0)
    if [ "${chunks:-0}" = "0" ]; then
      echo "[up] RAG 索引为空，开始灌库（首次较慢）"
      curl -sf -X POST -H "Content-Type: application/json" -d '{}' \
        http://127.0.0.1:8000/admin/rag/ingest >/dev/null 2>&1 \
        && echo "[up] RAG 灌库完成" || echo "[up] RAG 灌库跳过（embedding 不可用）"
    fi
    exit 0
  fi
  sleep 1
done

echo "[up] 健康检查超时"
exit 1
