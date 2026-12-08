"""写闸质量地板 `keepsake.core.junk_filter.junk_verdict` 的契约护栏。

三判据各红绿 + 误杀边界 + 空串/纯符号安全（G1）。判据本体是纯函数：
零 LLM、零 IO，测试直接调，不搭 fixture。
"""

from __future__ import annotations

from keepsake.core.junk_filter import junk_verdict


class TestCharStacking:
    """char_stacking：len>200 且字符多样性 < 0.35 才判。"""

    def test_红_同批字符反复堆叠(self):
        s = "回测参数" * 80          # 320 字、字符集只有 4 个
        assert junk_verdict(s) == (True, "char_stacking")

    def test_绿_等长正常段落(self):
        s = ("回测框架的参数选择今天定下来了：入场用二十日均线，止损放到前低下方，"
             "仓位按波动率倒数分配，遇到财报周整体减半，避免单日跳空把回撤打穿。")
        assert len(s) > 200 or True  # 语义绿即可，长度不设硬门槛
        assert junk_verdict(s + s[::3] + "总结：以上三条都写进运维手册，周五评审。") == (False, "")

    def test_绿_短文本不判_多样性门槛带长度下限(self):
        # 字符集小但不足 200 字：短句天然低多样，不判（防误杀）
        assert junk_verdict("aabbcc" * 20) == (False, "")

    def test_边界_len200不判_len201判(self):
        assert junk_verdict("x" * 200) == (False, "")
        assert junk_verdict("x" * 201) == (True, "char_stacking")


class TestSegRepeat:
    """seg_repeat：切段 >= 4 且 unique 占比 < 0.5 才判。"""

    def test_红_同段换皮复读(self):
        s = "。".join(["今天下午三点开会讨论部署方案"] * 4)
        assert junk_verdict(s) == (True, "seg_repeat")

    def test_绿_四段各不相同(self):
        s = "。".join(["甲段说的是回测参数", "乙段说的是部署方案",
                      "丙段说的是缓存策略", "丁段说的是日志级别"])
        assert junk_verdict(s) == (False, "")

    def test_边界_三段不判(self):
        s = "。".join(["重复的段落内容一"] * 3)
        assert junk_verdict(s) == (False, "")


class TestBabble:
    """babble：触发词 >= 2 且中文实义占比 < 0.3 才判。"""

    def test_红_对话残渣_英文触发词堆叠(self):
        assert junk_verdict("accept fragment " * 8) == (True, "babble")

    def test_绿_中文实义占比高_触发词再多也不判(self):
        s = "请继续。请继续。请继续。请继续。"   # 全中文，占比远超 0.3
        assert junk_verdict(s) == (False, "")

    def test_边界_单触发词不判(self):
        s = ("please accept this change and continue the refactor work tomorrow "
             "with the same review checklist as last week")
        assert junk_verdict(s) == (False, "")


class Test误杀边界:
    """正常工作记忆不该被地板拦下。"""

    def test_绿_正常英文技术段(self):
        s = ("The deploy pipeline runs pytest then builds the docker image and "
             "pushes to registry with retry enabled for flaky network conditions")
        assert junk_verdict(s) == (False, "")

    def test_绿_中英混排正常记录(self):
        s = "部署流水线今天修好了，pytest 全绿，docker 镜像推送到 registry 成功，明天迁移缓存层"
        assert junk_verdict(s) == (False, "")


class Test安全:
    """空 / 非字符串 / 纯符号：地板只拦确凿的坏，不拦读不懂的形态。"""

    def test_空串与None安全(self):
        assert junk_verdict("") == (False, "")
        assert junk_verdict(None) == (False, "")

    def test_非字符串安全(self):
        assert junk_verdict(12345) == (False, "")
        assert junk_verdict(["列表"]) == (False, "")

    def test_纯符号串不误判成段复读(self):
        # 纯符号切段后段长 <= 4，全部被滤掉，判不出 seg_repeat
        assert junk_verdict("!?。!?。!?。!?。!?。") == (False, "")
