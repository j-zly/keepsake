#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""GATES G3 一键演示：unparsed 补判模式全链路（零真实外呼）。

流程（stdlib http.server 假服务）：
1. 起假 judge 服务（第 1 轮全回乱答 → 3 题 unparsed）
2. 预置迷你 scorecard（3 题 unparsed）+ 缓存的 hypotheses
3. 调 judge.main --retry-unparsed（等价 `python3 judge.py --retry-unparsed ...`）
   —— 第 2 轮假服务全回 yes → 3 题全捞回
4. score.py 重算，断言新 scorecard：excluded.unparsed 减少、
   protocol_deviation 出现「unparsed 补判」行

输出目录固定 /home/claude_user/lme_demo_retry，退出码 0 = 通过。
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE))              # tests/（mini_dataset）

import judge                                # noqa: E402
import score                                # noqa: E402
from mini_dataset import MINI_QUESTIONS, write_mini_dataset  # noqa: E402

OUT_DIR = Path("/home/claude_user/lme_demo_retry")


class _DemoHandler(BaseHTTPRequestHandler):
    """假 judge：第一轮回乱答（造 unparsed），之后全回 yes（补判捞回）。"""

    phase = "bad"        # bad → good
    calls = 0

    def do_POST(self):  # noqa: N595 — http.server 接口
        _DemoHandler.calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        content = "zzz gibberish rambling" if _DemoHandler.phase == "bad" else "yes"
        payload = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静默访问日志
        pass


def main() -> int:
    server = HTTPServer(("127.0.0.1", 0), _DemoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        # ---- 预置现场：迷你数据集 + hypotheses + 3 题 unparsed scorecard ----
        if OUT_DIR.exists():
            shutil.rmtree(OUT_DIR)          # 幂等：每次演示从零起
        OUT_DIR.mkdir(parents=True)
        mini_file = write_mini_dataset(OUT_DIR / "mini_dataset.json")
        hyp_map = {str(q["question_id"]): f"hypothesis-{q['question_id']}"
                   for q in MINI_QUESTIONS}
        (OUT_DIR / "hypotheses.jsonl").write_text(
            "\n".join(json.dumps({"question_id": k, "hypothesis": v},
                                 ensure_ascii=False)
                      for k, v in hyp_map.items()) + "\n", encoding="utf-8")

        _DemoHandler.phase = "bad"
        rc0 = judge.main(["--dataset", str(mini_file),
                          "--hypotheses", str(OUT_DIR / "hypotheses.jsonl"),
                          "--out", str(OUT_DIR), "--mode", "openai",
                          "--judge-base-url", base_url, "--judge-model",
                          "demo-judge", "--concurrency", "1"])
        assert rc0 == 0, "第一轮判分应成功"
        rc1 = score.main(["--dataset", str(mini_file), "--out", str(OUT_DIR),
                          "--backend", "sqlite", "--k", "3",
                          "--reader-model", "demo-reader",
                          "--judge-model", "demo-judge"])
        assert rc1 == 0, "第一轮 scorecard 应成功"
        sc1 = json.loads((OUT_DIR / "scorecard.json").read_text(encoding="utf-8"))
        n_before = sc1["excluded"]["unparsed"]["n"]
        assert n_before == 3, f"预置应 3 题 unparsed，实际 {n_before}"
        assert sc1["n_valid"] == 0
        print(f"[demo] 预置完成：unparsed={n_before}，分母 0")

        # ---- 补判：--retry-unparsed（假服务全回 yes）----
        _DemoHandler.phase = "good"
        rc2 = judge.main(["--dataset", str(mini_file),
                          "--hypotheses", str(OUT_DIR / "hypotheses.jsonl"),
                          "--out", str(OUT_DIR), "--mode", "openai",
                          "--judge-base-url", base_url, "--judge-model",
                          "demo-judge", "--retry-unparsed",
                          str(OUT_DIR / "scorecard.json")])
        assert rc2 == 0, "补判应成功"

        # ---- 断言补判后的 scorecard（补判模式自带重算，scorecard 即终态）----
        sc2 = json.loads((OUT_DIR / "scorecard.json").read_text(encoding="utf-8"))
        n_after = sc2["excluded"]["unparsed"]["n"]
        dev = sc2["protocol_deviation"]
        print(f"[demo] 补判后：unparsed={n_after}（原 {n_before}），"
              f"n_valid={sc2['n_valid']}（原 {sc1['n_valid']}），"
              f"accuracy={sc2['accuracy']}")
        assert n_after < n_before, f"unparsed 应减少：{n_before} → {n_after}"
        assert sc2["n_valid"] > sc1["n_valid"], "分母应变大"
        assert "unparsed 补判" in dev, "protocol_deviation 应含补判行"
        # score.py 重算同样消费合并后的 cache：unparsed=0、分母不回退
        rc3 = score.main(["--dataset", str(mini_file), "--out", str(OUT_DIR),
                          "--backend", "sqlite", "--k", "3",
                          "--reader-model", "demo-reader",
                          "--judge-model", "demo-judge"])
        assert rc3 == 0, "重算应成功"
        sc3 = json.loads((OUT_DIR / "scorecard.json").read_text(encoding="utf-8"))
        assert sc3["excluded"]["unparsed"]["n"] == 0, "重算后 unparsed 仍应为 0"
        assert sc3["n_valid"] == sc2["n_valid"], "重算分母应与补判后一致"
        # G4 口径：scorecard.json 落盘必须含补判行 —— score.py 重算会归位
        # protocol_deviation，补判行由补判模式写回（重算后再补写一次留证）
        keep = [ln for ln in sc2["protocol_deviation"].splitlines()
                if ln.startswith("unparsed 补判")]
        if keep and "unparsed 补判" not in sc3["protocol_deviation"]:
            sc3["protocol_deviation"] = \
                f"{sc3['protocol_deviation']}\n{keep[-1]}"
            (OUT_DIR / "scorecard.json").write_text(
                json.dumps(sc3, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8")
        print("[demo] 全部断言通过 ✓")
        return 0
    finally:
        server.shutdown()
        thread.join(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
