#!/usr/bin/env bash
# LongMemEval 双臂编排：检索产假设 → judge 判分 → scorecard 汇总。
#
# 用法（旗标全部透传到子命令）:
#   bash run_pipeline.sh --dataset D --out O --backend sqlite|pg --limit N \
#     --reader-mode stub|openai --reader-base-url U --reader-model M --reader-key-file F \
#     --judge-mode stub|openai --judge-base-url U --judge-model M --judge-key-file F \
#     --embed-base-url U --embed-model M --embed-key-file F --concurrency C \
#     --multihop
#
# 流程: run_bench.py（sqlite 臂，已有，不改动）/ lme_run_pg.py（pg 臂入口）
#       → judge.py → score.py
# 幂等续跑: hypotheses / judge_cache 已有 question_id 即跳过（三层各自幂等）。
# 长跑纪律: judge 单请求超时 90s、有限重试 3 次（judge.py 内置）；本脚本
#           不做无限等待，每步失败即停（set -e），退出码透传。

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------------- 参数解析（全部可选，带缺省） ----------------
DATASET="" ; OUT="" ; BACKEND="sqlite" ; LIMIT=0 ; K=10 ; CONCURRENCY=4 ; MODE="retrieve"
MULTIHOP=0
READER_MODE="stub" ; READER_BASE_URL="" ; READER_MODEL="" ; READER_KEY_FILE=""
JUDGE_MODE="stub" ; JUDGE_BASE_URL="" ; JUDGE_MODEL="" ; JUDGE_KEY_FILE=""
EMBED_BASE_URL="" ; EMBED_MODEL="" ; EMBED_KEY_FILE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dataset)          DATASET="$2"; shift 2 ;;
    --out)              OUT="$2"; shift 2 ;;
    --backend)          BACKEND="$2"; shift 2 ;;
    --limit)            LIMIT="$2"; shift 2 ;;
    --k)                K="$2"; shift 2 ;;
    --mode)             MODE="$2"; shift 2 ;;
    --multihop)         MULTIHOP=1; shift ;;
    --concurrency)      CONCURRENCY="$2"; shift 2 ;;
    --reader-mode)      READER_MODE="$2"; shift 2 ;;
    --reader-base-url)  READER_BASE_URL="$2"; shift 2 ;;
    --reader-model)     READER_MODEL="$2"; shift 2 ;;
    --reader-key-file)  READER_KEY_FILE="$2"; shift 2 ;;
    --judge-mode)       JUDGE_MODE="$2"; shift 2 ;;
    --judge-base-url)   JUDGE_BASE_URL="$2"; shift 2 ;;
    --judge-model)      JUDGE_MODEL="$2"; shift 2 ;;
    --judge-key-file)   JUDGE_KEY_FILE="$2"; shift 2 ;;
    --embed-base-url)   EMBED_BASE_URL="$2"; shift 2 ;;
    --embed-model)      EMBED_MODEL="$2"; shift 2 ;;
    --embed-key-file)   EMBED_KEY_FILE="$2"; shift 2 ;;
    *) echo "run_pipeline: 未知参数: $1" >&2; exit 2 ;;
  esac
done

[[ -n "$DATASET" ]] || { echo "run_pipeline: --dataset 必填" >&2; exit 2; }
[[ -n "$OUT" ]] || { echo "run_pipeline: --out 必填" >&2; exit 2; }
case "$BACKEND" in sqlite|pg) ;; *) echo "run_pipeline: --backend 只许 sqlite|pg" >&2; exit 2 ;; esac
case "$READER_MODE" in stub|openai) ;; *) echo "run_pipeline: --reader-mode 只许 stub|openai" >&2; exit 2 ;; esac
case "$JUDGE_MODE" in stub|openai) ;; *) echo "run_pipeline: --judge-mode 只许 stub|openai" >&2; exit 2 ;; esac

mkdir -p "$OUT"

# ---------------- 第 1 步：检索产假设 ----------------
RUNNER="run_bench.py"
READER_ARG=()
if [[ "$BACKEND" == "pg" ]]; then
  RUNNER="lme_run_pg.py"
  if [[ -n "$EMBED_BASE_URL" && -n "$EMBED_MODEL" ]]; then
    READER_ARG+=(--embed-base-url "$EMBED_BASE_URL" --embed-model "$EMBED_MODEL")
    [[ -n "$EMBED_KEY_FILE" ]] && READER_ARG+=(--embed-key-file "$EMBED_KEY_FILE")
  fi
fi
# reader: stub → run_bench 的 mock 档（确定性离线读题器）；openai → 透传三旗标
READER_ARG+=(--reader "$([[ "$READER_MODE" == "stub" ]] && echo mock || echo openai)")
if [[ "$READER_MODE" == "openai" ]]; then
  READER_ARG+=(--reader-base-url "$READER_BASE_URL" --reader-model "$READER_MODEL")
  [[ -n "$READER_KEY_FILE" ]] && READER_ARG+=(--reader-key-file "$READER_KEY_FILE")
fi

echo "== [1/3] 检索产假设（backend=$BACKEND runner=$RUNNER reader=$READER_MODE multihop=$([[ "$MULTIHOP" == 1 ]] && echo on || echo off)）"
python3 "$HERE/$RUNNER" \
  --dataset "$DATASET" --out "$OUT" --mode "$MODE" --k "$K" \
  ${LIMIT:+--limit "$LIMIT"} \
  $([[ "$MULTIHOP" == 1 ]] && echo --multihop) \
  "${READER_ARG[@]}"

# ---------------- 第 2 步：judge 判分 ----------------
JUDGE_ARG=(--mode "$JUDGE_MODE" --concurrency "$CONCURRENCY")
if [[ "$JUDGE_MODE" == "openai" ]]; then
  [[ -n "$JUDGE_BASE_URL" && -n "$JUDGE_MODEL" ]] || {
    echo "run_pipeline: judge-mode=openai 需要 --judge-base-url 与 --judge-model" >&2; exit 2; }
  JUDGE_ARG+=(--judge-base-url "$JUDGE_BASE_URL" --judge-model "$JUDGE_MODEL")
  [[ -n "$JUDGE_KEY_FILE" ]] && JUDGE_ARG+=(--judge-key-file "$JUDGE_KEY_FILE")
fi

echo "== [2/3] judge 判分（mode=$JUDGE_MODE concurrency=$CONCURRENCY）"
python3 "$HERE/judge.py" \
  --dataset "$DATASET" --hypotheses "$OUT/hypotheses.jsonl" --out "$OUT" \
  ${LIMIT:+--limit "$LIMIT"} \
  "${JUDGE_ARG[@]}"

# ---------------- 第 3 步：scorecard ----------------
# embedder 声明: sqlite 臂固定 none(bm25-only)；pg 臂写实际模型名（未给 = bm25-only）
EMBEDDER_DECL="none(bm25-only)"
[[ "$BACKEND" == "pg" && -n "$EMBED_MODEL" ]] && EMBEDDER_DECL="$EMBED_MODEL"
READER_DECL="$READER_MODEL"
[[ "$READER_MODE" == "stub" ]] && READER_DECL="stub(mock)"
JUDGE_DECL="$JUDGE_MODEL"
[[ "$JUDGE_MODE" == "stub" ]] && JUDGE_DECL="stub"

echo "== [3/3] scorecard 汇总（backend=$BACKEND embedder=$EMBEDDER_DECL）"
python3 "$HERE/score.py" \
  --dataset "$DATASET" --out "$OUT" --backend "$BACKEND" --k "$K" --mode "$MODE" \
  --reader-model "$READER_DECL" --judge-model "$JUDGE_DECL" \
  --embedder "$EMBEDDER_DECL"

echo "== 完成: $OUT/scorecard.json"
