"""KB 检索评测台的单测（scripts/kb_eval.py）。

三块（任务书 kb_eval_harness 白名单 3）：
  1. 指标纯函数手算对表：recall@k / nDCG@10 / MRR 各 3 组，含 k > 命中数、
     0 命中、首条命中 —— 期望值全部**手算**（1/log2(i+1) 逐位写出），不许
     「拿实现算实现」；
  2. golden 校验器：题数≠50、qid 重复、relevant 指向 corpus 外 id、单题多 id
     ⇒ 各自报错；合法集不报；
  3. 假检索器注入：monkeypatch `kb_service.search_documents` 返回固定 ids，
     验证 run_eval 主流程全绿且**不碰真库**（连 DSN 都不配，配了也连不上）；
  4. r2 续修：`--validate-only` 语料缺失 ⇒ 退出 2（不再假绿灯）；
     `meta.mode`/逐题 mode 透传聚合；golden 出题纪律（全中文 8–40 字、
     标题词元重合率 <50%，口径见 docs/kb-eval.md）。

不连任何库：本文件所有用例都是纯函数 / monkeypatch，无 PG_ONLY 档。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_SCRIPTS))
import kb_eval  # noqa: E402

#: 语料导出文件（golden 的 relevant∈corpus 校验用）。默认沿用 108 采集机的
#: 路径，其它环境用 KB_EVAL_CORPUS 指过去（不在位 ⇒ 相关用例 skip，不假绿）。
CORPUS_PATH = Path(os.environ.get("KB_EVAL_CORPUS", "/home/claude_user/kb_eval_corpus.json"))


# ---------------------------------------------------------------------------
# 1. 指标纯函数 —— 手算对表
# ---------------------------------------------------------------------------

class TestRecallAtK:
    """recall@k：doc 级去重后的前 k 条是否含相关 doc（每题唯一相关 ⇒ 0/1）。"""

    def test_首条命中(self):
        # 第 1 条即相关 ⇒ recall@1 = 1
        assert kb_eval.recall_at_k(["9", "2", "3"], ["9"], 1) == 1.0

    def test_第3条命中_k2不算_k3算(self):
        # 命中在第 3 位：k=2 截断在内 ⇒ 0；k=3 ⇒ 1（k 档恰好覆盖命中位次）
        assert kb_eval.recall_at_k(["1", "2", "3"], ["3"], 2) == 0.0
        assert kb_eval.recall_at_k(["1", "2", "3"], ["3"], 3) == 1.0

    def test_零命中与k超过命中数(self):
        # 0 命中：k 再大也是 0；k=10 > 列表长 3 ⇒ 照常取前 10 条（全列表）
        assert kb_eval.recall_at_k(["1", "2", "3"], ["9"], 5) == 0.0
        assert kb_eval.recall_at_k(["1", "2", "3"], ["3"], 10) == 1.0


class TestNdcgAt10:
    """nDCG@10（二值相关）：DCG/IDCG，增益 1/log2(i+1)。"""

    def test_首条命中_等于1(self):
        # DCG = 1/log2(2) = 1.0；IDCG（相关排第 1）= 1.0 ⇒ nDCG = 1.0
        assert kb_eval.ndcg_at_k(["9", "1", "2"], ["9"], 10) == pytest.approx(1.0)

    def test_第3位命中_手算0_6309(self):
        # DCG = 1/log2(4) = 0.5；IDCG = 1/log2(2) = 1.0
        # 1/log2(4) = 1/2 = 0.5 —— 手算 nDCG = 0.5
        assert kb_eval.ndcg_at_k(["1", "2", "9", "4"], ["9"], 10) == pytest.approx(0.5)

    def test_0命中为0_相关集为0定义0(self):
        # 0 命中 ⇒ DCG=0 ⇒ nDCG=0；relevant 为空 ⇒ IDCG=0 ⇒ 定义 0（不抛除零）
        assert kb_eval.ndcg_at_k(["1", "2", "3"], ["9"], 10) == 0.0
        assert kb_eval.ndcg_at_k(["1", "2", "3"], [], 10) == 0.0


class TestMrrAt10:
    """MRR@10：第一个命中位次的倒数（截断在前 k 条），0 命中 = 0。"""

    def test_首条命中_倒数是1(self):
        assert kb_eval.mrr_at_k(["9", "2", "3"], ["9"], 10) == 1.0

    def test_第4位命中_倒数是0_25(self):
        assert kb_eval.mrr_at_k(["1", "2", "3", "9"], ["9"], 10) == pytest.approx(0.25)

    def test_k内未命中与0命中(self):
        # 命中在第 4 位但 k=3 截断 ⇒ 0；整列无相关 ⇒ 0
        assert kb_eval.mrr_at_k(["1", "2", "3", "9"], ["9"], 3) == 0.0
        assert kb_eval.mrr_at_k(["1", "2", "3"], ["9"], 10) == 0.0


class TestDedupDocIds:
    """chunk 级出参 → doc 级去重（保序、首次出现位次）。"""

    def test_保序去重_跳过空docid(self):
        items = [{"doc_id": "7"}, {"doc_id": "7"}, {"doc_id": ""},
                 {"doc_id": "9"}, {"doc_id": "7"}]
        assert kb_eval.dedup_doc_ids(items) == ["7", "9"]

    def test_整数id转字符串比对(self):
        # golden 里 relevant 是整数，出参 doc_id 是 str —— 统一转 str 再比
        assert kb_eval.rank_of_first_hit(["7", "9"], [9]) == 2


# ---------------------------------------------------------------------------
# 2. golden 校验器
# ---------------------------------------------------------------------------

CORPUS_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]


def _q(qid: str, rel, query: str = "这个问题是问什么的呢") -> dict:
    return {"qid": qid, "query": query, "relevant": rel}


class TestValidateGolden:
    def test_题数不是50(self):
        golden = [_q(f"q{i:02d}", [1]) for i in range(49)]
        errs = kb_eval.validate_golden(golden, CORPUS_IDS)
        assert any("题数必须是 50" in e for e in errs)

    def test_qid重复(self):
        golden = [_q("q01", [1]), _q("q01", [2])] + [_q(f"q{i:02d}", [1]) for i in range(2, 50)]
        errs = kb_eval.validate_golden(golden, CORPUS_IDS)
        assert any("qid 重复" in e and "q01" in e for e in errs)

    def test_relevant指向corpus外id(self):
        golden = [_q("q01", [99999])] + [_q(f"q{i:02d}", [1]) for i in range(2, 50)]
        errs = kb_eval.validate_golden(golden, CORPUS_IDS)
        assert any("不在 corpus" in e and "99999" in e for e in errs)

    def test_单题多个relevant_id(self):
        golden = [_q("q01", [1, 2])] + [_q(f"q{i:02d}", [1]) for i in range(2, 50)]
        errs = kb_eval.validate_golden(golden, CORPUS_IDS)
        assert any("恰好 1 个" in e and "q01" in e for e in errs)

    def test_单doc被3题引用(self):
        golden = [_q("q01", [1]), _q("q02", [1]), _q("q03", [1])]
        golden += [_q(f"q{i:02d}", [2]) for i in range(4, 50)]
        errs = kb_eval.validate_golden(golden, CORPUS_IDS)
        assert any("上限 2" in e and "doc 1" in e for e in errs)

    def test_合法集零错误(self):
        # 50 题：doc1×2 + doc2×2 + 其余 46 题各指一个不同 doc（doc3..doc48）
        golden = [_q("q01", [1]), _q("q02", [1]), _q("q03", [2]), _q("q04", [2])]
        golden += [_q(f"q{i:02d}", [i - 1]) for i in range(5, 51)]
        errs = kb_eval.validate_golden(golden, CORPUS_IDS + list(range(11, 50)))
        assert errs == []

    def test_非数组顶层(self):
        assert kb_eval.validate_golden({"qid": "q01"}, CORPUS_IDS) != []


# ---------------------------------------------------------------------------
# 3. 假检索器注入 —— 主流程不碰真库
# ---------------------------------------------------------------------------

class TestRunEvalInjected:
    """monkeypatch search_documents 返回固定 ids：主流程全绿、零真库依赖。"""

    def test_固定检索器_指标对表(self, monkeypatch):
        # 检索器：q1 命中 doc7 在第 1 位；q2 命中 doc8 在第 3 位；q3 永不命中
        def fake_search(query: str):
            table = {
                "q1的问题是什么呀": [{"doc_id": "7"}, {"doc_id": "1"}],
                "q2的问题是什么呀": [{"doc_id": "1"}, {"doc_id": "2"}, {"doc_id": "8"}],
                "q3的问题是什么呀": [{"doc_id": "1"}, {"doc_id": "2"}],
            }
            return {"mode": "seg", "items": table[query]}

        monkeypatch.setattr(kb_eval.kb_service, "search_documents", fake_search)
        golden = [
            {"qid": "q1", "query": "q1的问题是什么呀", "relevant": [7]},
            {"qid": "q2", "query": "q2的问题是什么呀", "relevant": [8]},
            {"qid": "q3", "query": "q3的问题是什么呀", "relevant": [9]},
        ]
        out = kb_eval.run_eval(fake_search, golden, [1, 5, 10])
        m = out["metrics"]
        # 手算：recall@1 = 1/3（q1），recall@5 = 2/3（q1+q2），recall@10 = 2/3
        assert m["recall@1"] == pytest.approx(0.3333)   # run_eval 按 round(…, 4) 输出
        assert m["recall@5"] == pytest.approx(0.6667)
        assert m["recall@10"] == pytest.approx(0.6667)
        # nDCG@10：q1=1.0、q2=1/log2(4)=0.5、q3=0 ⇒ 均值 = 0.5
        assert m["ndcg@10"] == pytest.approx(0.5)       # (1.0 + 0.5 + 0) / 3
        # MRR@10：1 + 1/3 + 0 = 4/3 ⇒ /3 = 4/9
        assert m["mrr@10"] == pytest.approx(0.4444)     # (1 + 1/3 + 0)/3 = 4/9
        # 逐题出参形状
        per = {x["qid"]: x for x in out["questions"]}
        assert per["q1"]["rank_of_first_hit"] == 1
        assert per["q1"]["hits"] == ["7"]
        assert per["q2"]["rank_of_first_hit"] == 3
        assert per["q3"]["rank_of_first_hit"] is None
        assert per["q3"]["hits"] == []

    def test_单题异常不拖垮整轮(self, monkeypatch):
        calls = {"n": 0}

        def flaky_search(query: str):
            calls["n"] += 1
            if "爆" in query:
                raise RuntimeError("boom")
            return {"mode": "seg", "items": [{"doc_id": "5"}]}

        monkeypatch.setattr(kb_eval.kb_service, "search_documents", flaky_search)
        golden = [
            {"qid": "ok1", "query": "正常的问题", "relevant": [5]},
            {"qid": "boom", "query": "会爆炸的问题", "relevant": [5]},
            {"qid": "ok2", "query": "第二个正常问题", "relevant": [5]},
        ]
        out = kb_eval.run_eval(flaky_search, golden, [1, 5, 10])
        per = {x["qid"]: x for x in out["questions"]}
        assert "error" in per["boom"] and "RuntimeError" in per["boom"]["error"]
        assert per["ok1"]["rank_of_first_hit"] == 1
        # 指标分母只算跑通的 2 题 ⇒ 全 1.0
        assert out["metrics"]["recall@1"] == pytest.approx(1.0)

    def test_主流程不碰真库_环境无DSN(self, monkeypatch):
        # DSN 未配置 ⇒ 真 search_documents 会抛 kb_unconfigured；
        # 假检索器注入后整轮跑通 = 主流程没走真连接路径。
        monkeypatch.delenv("KEEPSAKE_PG_DSN", raising=False)

        def fake_search(query: str):
            return {"mode": "seg", "items": [{"doc_id": "3"}]}

        monkeypatch.setattr(kb_eval.kb_service, "search_documents", fake_search)
        golden = [{"qid": "q1", "query": "随便问点什么吧", "relevant": [3]}]
        out = kb_eval.run_eval(fake_search, golden, [1, 5, 10])
        assert out["metrics"]["recall@1"] == pytest.approx(1.0)


class TestReadonlyDsn:
    """DSN 只读注入：追加 options；已带的幂等。"""

    def test_追加只读options(self):
        out = kb_eval.force_readonly_dsn("host=127.0.0.1 dbname=x")
        assert "default_transaction_read_only=on" in out
        assert out.startswith("host=127.0.0.1 dbname=x ")

    def test_已带则原样返回(self):
        dsn = "host=x options='-c default_transaction_read_only=on'"
        assert kb_eval.force_readonly_dsn(dsn) == dsn

    def test_URI形式走query参数(self):
        # URI DSN 拼空格 conninfo 会被 libpq 当 dbname ⇒ 必须走 ?options=（URL 编码）
        out = kb_eval.force_readonly_dsn("postgresql://u:p@h:5432/db")
        assert out.startswith("postgresql://u:p@h:5432/db?options=")
        assert " " not in out
        assert "default_transaction_read_only%3Don" in out
        assert "%20" in out

    def test_URI已有查询参数用and拼接(self):
        out = kb_eval.force_readonly_dsn("postgres://u@h/db?sslmode=require")
        assert out.startswith("postgres://u@h/db?sslmode=require&options=")

    def test_URI幂等(self):
        dsn = "postgresql://u@h/db?options=-c%20default_transaction_read_only%3Don"
        assert kb_eval.force_readonly_dsn(dsn) == dsn


class TestGoldenFile:
    """仓库里的 evals/golden_kb_50.json 对照 /home/claude_user/kb_eval_corpus.json 自校验（G2）。"""

    def test_仓库golden集自校验(self):
        golden_path = Path(__file__).resolve().parents[1] / "evals" / "golden_kb_50.json"
        corpus_path = CORPUS_PATH
        if not golden_path.exists() or not corpus_path.exists():
            pytest.skip("golden/语料文件不在本环境")
        golden = json.loads(golden_path.read_text(encoding="utf-8"))
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        corpus_ids = [d["id"] for d in corpus]
        errs = kb_eval.validate_golden(golden, corpus_ids)
        assert errs == []


# ---------------------------------------------------------------------------
# 4. r2 续修 —— 语料缺失硬失败 / meta.mode / golden 质量口径
# ---------------------------------------------------------------------------

class TestValidateOnlyCorpusMissing:
    """F4 回归：`--validate-only` 语料文件不存在 ⇒ 校验失败退出（不再假绿灯）。"""

    def test_语料缺失即非0退出(self, tmp_path, capsys):
        golden_path = tmp_path / "golden.json"
        golden_path.write_text(json.dumps(
            [{"qid": f"q{i:02d}", "query": "这是一个测试用的提问" * 2, "relevant": [1]}
             for i in range(50)]), encoding="utf-8")
        missing = tmp_path / "no_such_corpus.json"
        assert not missing.exists()
        # 直测 main 的取数路径（不连库）：语料缺失 ⇒ SystemExit(2) + 报错原文
        with pytest.raises(SystemExit) as ei:
            kb_eval._load_corpus(str(missing))
        assert ei.value.code == 2
        assert "语料文件不存在" in capsys.readouterr().err
        # 语料在位 ⇒ 正常返回 id 集（对照：不是永远报错）
        corpus_path = tmp_path / "corpus.json"
        corpus_path.write_text(json.dumps([{"id": i} for i in range(1, 60)]),
                               encoding="utf-8")
        assert kb_eval._load_corpus(str(corpus_path)) == list(range(1, 60))


class TestRunEvalMode:
    """检索器回包的 mode 逐题透传 + 聚合（meta.mode / modes）。"""

    def test_mode透传聚合_单路与多路(self, monkeypatch):
        def fake_search(query: str):
            mode = "hybrid+rerank" if "一" in query else "seg"
            return {"mode": mode, "items": [{"doc_id": "3"}]}

        golden = [{"qid": "q1", "query": "第一个问题问什么呢", "relevant": [3]},
                  {"qid": "q2", "query": "第二个问题问什么呢", "relevant": [3]}]
        out = kb_eval.run_eval(fake_search, golden, [1, 5, 10])
        assert out["mode"] == "hybrid+rerank"        # 首题值
        assert out["modes"] == ["hybrid+rerank", "seg"]  # 全量去重，按出现序
        assert out["questions"][0]["mode"] == "hybrid+rerank"
        assert out["questions"][1]["mode"] == "seg"


class TestGoldenQuality:
    """golden 出题纪律（词元口径见 docs/kb-eval.md，测试与脚本共用同一份实现）。"""

    REPO = Path(__file__).resolve().parents[1]

    def test_全中文8到40字_标题重合率低于50_校验器接住违规(self):
        golden_path = self.REPO / "evals" / "golden_kb_50.json"
        corpus_path = CORPUS_PATH
        if not golden_path.exists() or not corpus_path.exists():
            pytest.skip("golden/语料文件不在本环境")
        golden = json.loads(golden_path.read_text(encoding="utf-8"))
        titles = {str(d["id"]): str(d.get("title") or "")
                  for d in json.loads(corpus_path.read_text(encoding="utf-8"))}
        # 仓库 golden 全量断言：含汉字 / 8–40 字 / 标题词元重合率 <50%
        errs = kb_eval.validate_golden_quality(golden, titles)
        assert errs == []
        # 校验器对三类违规（纯英文 / 超长 / 抄标题）逐一打回
        sample = dict(golden[0])
        t = {str(sample["relevant"][0]): "doc-title 标题示例"}
        bad = [
            {**sample, "qid": "b1", "query": "pure english no hanzi at all here"},
            {**sample, "qid": "b2", "query": "超" * 41},
            {**sample, "qid": "b3", "query": "doc title 标题示例"},
        ]
        q_errs = kb_eval.validate_golden_quality(bad, t)
        assert any("不含汉字" in e for e in q_errs)
        assert any("长度" in e for e in q_errs)
        assert any("重合率" in e for e in q_errs)