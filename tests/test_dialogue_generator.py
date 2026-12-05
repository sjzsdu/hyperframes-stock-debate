import json
import unittest
from unittest.mock import patch

from stocktalk.modules.dialogue_generator import (SPOTLIGHT_VALUE_LIMIT, DialogueGenerationError,
                                                 DialogueGenerator, MonologueGenerator, clip_spotlight_value)


class DialogueGeneratorTests(unittest.TestCase):
    def _response(self):
        return json.dumps({"title": "平安银行（000001）：靠息差吃饭的生意", "turns": [
            {"speaker": "bull", "beat": "生意本质", "line": "银行的生意说简单也简单，把存款变成贷款，赚中间的息差，平安银行零售做得多，客户基础是关键。"},
            {"speaker": "bear", "beat": "行业追问", "line": "息差这门生意要看行业周期，利率下行的时候大家都紧，不良贷款率才是真功夫。"},
            {"speaker": "bull", "beat": "观点修正", "line": "这点我认同。增长不是直线，真正值得讨论的是管理层能否在周期波动里把客户关系变成更深的护城河。"},
        ]}, ensure_ascii=False)

    def test_generates_natural_ordered_turns(self):
        calls = []
        generator = DialogueGenerator({"dialogue": {"max_line_chars": 80}, "characters": {"bull": {"name": "新手"}}},
                                      runner=lambda argv, timeout: calls.append((argv, timeout)) or self._response())
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行", "price": 10.5}})
        self.assertNotIn("rounds", script)
        # 片尾风险提示轮（2026-11-15 第三版）：一轮一句、插在内容收束之前——
        # 风险轮在倒二位（说话人与最后一轮对调），最后一轮是模型的内容收束
        self.assertEqual([turn["speaker"] for turn in script["turns"]],
                         ["bull", "bear", "bear", "bull"])
        risk_turn = script["turns"][-2]
        self.assertIn("股市有风险", risk_turn["line"])
        self.assertIn("投资需谨慎", risk_turn["line"])
        self.assertIn("这点我认同", script["turns"][-1]["line"])  # 最后一句话是内容收束，不是免责声明
        self.assertEqual(script["turns"][0]["character_name"], "新手")
        self.assertTrue(all(len(turn["line"]) <= 80 for turn in script["turns"]))
        self.assertIn("不要编号、不要 Round", calls[0][0][calls[0][0].index("--message") + 1])
        self.assertIn("行业", calls[0][0][calls[0][0].index("--system") + 1])

    def test_debate_prompt_frames_trend_debate_covering_business_and_tape(self):
        """2026-12-05 用户反馈：debate drifting 成「读财报」。对辩形态的主轴必须是
        多空辩论这只股票的走势，证据铺满主营/财务/产业/盘面（含少量技术分析）四块；
        旧的「技术信号最多一句带过」偏向只保留在独白形态，不能再压在对辩上。"""
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        system = generator._system_prompt()
        message = generator._user_prompt({"code": "1"})
        # 生意主体不变：主营/行业/公司档案仍是讲生意的第一手依据
        self.assertIn("靠什么赚钱", system)
        self.assertIn("行业", system)
        self.assertIn("生意", system)
        # 公司档案（F10 解析出的主营/主营构成/管理层）是讲生意的第一手依据
        self.assertIn("公司档案", system)
        self.assertIn("主营构成", system)
        self.assertIn("管理层", system)
        self.assertIn("board", system)
        # 数据里没有的产品/客户/管理层一律不得脑补
        self.assertIn("不得编造", system)
        self.assertIn("至少一半的篇幅围绕公司业务和行业本身", message)
        # 对辩主轴：辩论走势，盘面与技术面要正面交锋，不再是「最多一句带过」
        self.assertIn("辩论这只股票的走势", system)
        self.assertIn("盘面与走势", system)
        self.assertIn("盘面与走势（含少量技术分析）", message)
        self.assertNotIn("技术信号最多作为一句带过的佐证", message)
        # 独白形态保持原行为：技术信号仍最多一句带过（默认值分叉，不能误伤独白）
        mono = MonologueGenerator(runner=lambda argv, timeout: self._response())
        mono_system = mono._system_prompt()
        mono_message = mono._user_prompt({"code": "1"})
        self.assertIn("技术信号最多作为一句带过的佐证", mono_message)
        self.assertNotIn("辩论这只股票的走势", mono_system)

    def test_prompt_budgets_characters_from_the_duration_target(self):
        """A 110s target must become a hard character budget, not 'about 2 minutes'."""
        generator = DialogueGenerator({"dialogue": {"min_duration_seconds": 70, "max_duration_seconds": 110,
                                                    "max_line_chars": 90}})
        message = generator._user_prompt({"code": "1"})
        self.assertIn("70-110 秒", message)
        # 110s * 4.8 chars/s = 528, 70s * 4.8 = 336
        self.assertIn("336-528 字", message)
        self.assertIn("45-90 字", message)
        self.assertNotIn("分钟之间", message)

    def test_short_form_prompt_switches_from_long_video_framing(self):
        generator = DialogueGenerator({"dialogue": {"min_duration_seconds": 45, "max_duration_seconds": 75}})
        message = generator._user_prompt({"code": "1"})
        self.assertIn("信息流短视频", message)
        self.assertNotIn("这是一条长视频", message)

    def test_style_audit_exposes_cliches_without_rewriting_lines(self):
        lines = [{"line": "说白了，这是一针见血的判断。"},
                 {"line": "说白了，这是一针见血的判断。"}]
        audit = DialogueGenerator._style_audit(lines)
        self.assertEqual(audit["cliche_count"], 2)
        self.assertEqual(audit["repeated_adjacent_lines"], 1)
        self.assertTrue(audit["flags"])

    def test_on_screen_cliches_from_cover_title_and_spotlight_are_flagged(self):
        """封面标题与首帧大卡不进口播，但一样是观众第一眼看到的字（2026-11-02 WAN-28）。"""
        response = json.dumps({
            "title": "平安银行（000001）：先说清这门生意",
            "spotlight": {"label": "息差", "value": "1.8%→1.5%"},
            "turns": [
                {"speaker": "bull", "beat": "生意本质",
                 "line": "存款变贷款赚息差，这个模式没变，变的是零售客户黏性。"},
                {"speaker": "bear", "beat": "行业追问",
                 "line": "息差收窄的时候客户黏性顶不住不良率，这笔账要重算。"},
            ]}, ensure_ascii=False)
        generator = DialogueGenerator({"dialogue": {"max_line_chars": 80}},
                                      runner=lambda argv, timeout: response)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})
        self.assertTrue(script["quality"]["on_screen_hits"])
        self.assertIn("no_rerun", script["sharpness"]["failed"])

    def test_default_budget_targets_a_two_to_five_minute_cut(self):
        """默认配置按 2-5 分钟算预算，轮次多、单轮短（2026-09-22 用户反馈）。

        轮数用典型单轮（60 字）估算而不是极值：极值会配出宽区间，
        模型往中间凑，长片的时长反而失控。
        """
        message = DialogueGenerator()._user_prompt({"code": "1"})
        self.assertIn("120-300 秒", message)
        self.assertIn("约 2-5 分钟", message)
        # 120s × 4.8 = 576 字，300s × 4.8 = 1440 字
        self.assertIn("576-1440 字", message)
        # 单轮 40-80 字，轮数按典型 60 字估 → 9-24 轮
        self.assertIn("40-80 字", message)
        self.assertIn("9-24 轮", message)
        # 长片要的是深度，prompt 必须点明这一点
        self.assertIn("这是一条长视频", message)
        # 节奏导向：多轮短交锋，但每轮仍要有新信息（2026-11-17 起这条规则归
        # 系统提示的「态度与交锋/风格要求」管，用户提示不再整段重复）
        self.assertIn("多轮短交锋", message)
        self.assertIn("按系统提示里的「态度与交锋」写", message)

    def test_fixed_duration_reads_as_a_single_minute_span(self):
        """--duration-minutes 4 会把上下限压成同一个值，prompt 别写成「约 4-4 分钟」。"""
        generator = DialogueGenerator({"dialogue": {"min_duration_seconds": 240, "max_duration_seconds": 240}})
        message = generator._user_prompt({"code": "1"})
        self.assertIn("（约 4 分钟）", message)
        self.assertNotIn("4-4 分钟", message)

    def test_prompt_puts_sentence_integrity_above_the_char_budget(self):
        """2026-09-22 000066 实锤：模型把字数上限当硬约束，把句子压成半截
        （「…产能释。」「…反而。」），配音照念，听感就是语音被掐掉。
        prompt 必须明确：字数是节奏参考，句子完整性优先，装不下拆轮。"""
        message = DialogueGenerator()._user_prompt({"code": "1"})
        self.assertIn("先把句子说完整", message)
        self.assertIn("宁可多拆一轮", message)
        self.assertIn("完整自然的话", message)

    def test_overlong_line_is_split_into_complete_continuation_turns(self):
        """模型没管住字数时，超长台词拆成同说话人的续轮——一个字不丢，
        也不再把半句硬截成「…产能释。」。"""
        long_line = ("政企采购的订单毛利其实不高，计算产业毛利率只有百分之十七，"
                     "但是它的粘性在于后续的运维和集成服务，客户一旦用了就很难换供应商，"
                     "这才是这门生意真正的护城河所在，也是利润率能慢慢爬起来的原因。")
        self.assertGreater(len(long_line), 80)
        response = json.dumps({"title": "t", "turns": [
            {"speaker": "bull", "beat": "生意本质", "line": long_line}]}, ensure_ascii=False)
        generator = DialogueGenerator({"dialogue": {"max_line_chars": 80},
                                       "characters": {"bull": {"name": "新手"}, "bear": {"name": "老手"}}},
                                      runner=lambda argv, timeout: response)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})
        # 剔除程序追加的风险提示轮（一轮、插在内容收束之前），不参与拆分断言
        turns = [t for t in script["turns"] if "股市有风险" not in t["line"]]
        self.assertGreater(len(turns), 1, "超长台词必须拆成多轮")
        self.assertTrue(all(turn["speaker"] == "bull" for turn in turns))
        self.assertTrue(all(len(turn["line"]) <= 80 for turn in turns))
        self.assertTrue(all(turn["beat"] == turns[0]["beat"] for turn in turns),
                        "续轮必须落在同一个节拍上")
        # 内容无损：拆分只会在断点处把句读点换成句号，文字一个不丢
        import re as _re
        strip = lambda s: _re.sub(r"[。！？…，、；：,]", "", s)
        self.assertEqual(strip("".join(turn["line"] for turn in turns)), strip(long_line))
        # 续轮是正常发言，不能被当成短回应跳过图板
        self.assertFalse(any(turn["short"] for turn in turns))

    def test_split_prefers_sentence_boundaries_over_hard_cuts(self):
        """拆分点优先落在完整句边界，切出来的每轮都以完整句收尾。"""
        generator = DialogueGenerator({"dialogue": {"max_line_chars": 40}})
        text = ("第一句话讲的是生意模式到底是什么。第二句话讲的是这门生意最要命的成本在哪里。"
                "第三句话讲的是现金流什么时候能转正。")
        pieces = generator._split_line(text)
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(piece[-1] in "。！？…" for piece in pieces))
        self.assertTrue(all(len(piece) <= 40 for piece in pieces))
        self.assertEqual("".join(pieces), text)

    def test_script_reports_estimated_speech_duration(self):
        """结果里带上字数与换算时长，好让流水线在渲染前就能提醒超长。"""
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})

        chars = sum(len(turn["line"]) for turn in script["turns"])
        self.assertEqual(script["char_count"], chars)
        self.assertAlmostEqual(script["estimated_seconds"], round(chars / 4.8, 1), places=1)

    def test_script_has_no_disclaimer_or_visual_prompt_fields(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})
        self.assertNotIn("disclaimer", script)
        for turn in script["turns"]:
            self.assertNotIn("visual_prompt", turn)

    def test_accepts_bailian_json_envelope(self):
        response = json.dumps({"content": json.dumps({"turns": [{"speaker": "bear", "line": "数据的边界比结论更重要。"}]}, ensure_ascii=False)})
        generator = DialogueGenerator(runner=lambda argv, timeout: response)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "1"})
        self.assertEqual(script["turns"][0]["speaker"], "bear")

    def test_rejects_missing_or_invalid_speaker(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: '{"turns":[{"speaker":"host","line":"x"}]}')
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            with self.assertRaises(DialogueGenerationError): generator.generate({"code": "1"})

    def test_prompt_includes_trimmed_recent_market_digest(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        message = generator._user_prompt(generator._compact_data({"technical": {"summary": {"rsi": 60}, "count": 2,
                                                                               "history": [{"timestamp": "2026-09-10", "price": {"current": 12.3, "change_pct": 1.2},
                                                                                           "macd": {"signal": "golden_cross"}}]}}))
        self.assertIn("rsi", message)
        self.assertIn("2026-09-10", message)
        self.assertIn("golden_cross", message)
        self.assertNotIn("\"history\"", message)

    def test_company_profile_replaces_raw_f10_tables_in_the_prompt(self):
        """F10 原文是几万字的制表框，进去只会挤掉别的内容；进 prompt 的是解析后的档案。"""
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        payload = generator._compact_data({"code": "600519", "f10": {
            "sections": {"公司概况": "│" * 40 + " 几万字的表格 "},
            "profile": {"主营业务": "茅台酒及系列酒的生产与销售", "所属行业": "食品饮料-酿酒",
                        "主营构成": {"报告期": "2026-06-30", "明细": [
                            {"项目": "茅台酒(产品)", "收入": "777.24亿", "收入占比(%)": "84.23", "毛利率(%)": "92.28"}]},
                        "管理层": [{"姓名": "陈华", "职务": "董事长"}]}}})
        self.assertEqual(payload["f10"]["主营业务"], "茅台酒及系列酒的生产与销售")
        self.assertEqual(payload["f10"]["主营构成"]["明细"][0]["毛利率(%)"], "92.28")
        self.assertNotIn("sections", payload["f10"])
        self.assertNotIn("几万字的表格", json.dumps(payload, ensure_ascii=False))

    def test_empty_company_profile_is_dropped_from_the_prompt(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        self.assertNotIn("f10", generator._compact_data({"code": "600519", "f10": {"sections": {}, "profile": {}}}))

    def test_market_metrics_go_into_prompt_with_explicit_units(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        payload = generator._compact_data({"code": "600519", "stockinfo": {
            "code": "600519", "name": "贵州茅台", "metrics": {"市值(亿元)": 16168.55, "换手率(%)": 0.09}}})
        self.assertEqual(payload["stockinfo"], {"市值(亿元)": 16168.55, "换手率(%)": 0.09})

    def test_news_digest_goes_into_prompt_and_empties_are_dropped(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        payload = generator._compact_data({"code": "6001-9X".replace("-", ""), "news": {"items": [
            {"title": "壹评级：线下自营店调价", "type": "其他", "source": "东方财富", "publish_time": "2026-09-09",
             "summary": "飞天由1753元上调至1766元", "url": "http://e.com/1"},
            {"title": ""},
        ]}})
        message = generator._user_prompt(payload)
        self.assertIn("线下自营店调价", message)
        self.assertIn("2026-09-09", message)
        self.assertIn("飞天由1753元上调至1766元", message)
        self.assertNotIn("url", message)
        self.assertIn("news", payload)

        empty = generator._compact_data({"code": "600519", "news": {"items": []}})
        self.assertNotIn("news", empty)


    # ---- 剧本骨架：结构不再由 prompt 字符串里的固定主线决定 ---------------

    def _arc_response(self):
        """带 beat / 互动字段的完整响应。"""
        return json.dumps({
            "title": "华瓷股份（001216）：九成收入靠色釉陶瓷",
            "turns": [
                {"speaker": "bull", "beat": "revenue", "line": "上半年 5.76 亿营收里色釉陶瓷占了 90.56%，毛利率 33.52%。"},
                {"speaker": "bear", "beat": "margin", "line": "九成收入压在一类产品上，抗风险能力得再看两眼。"},
                {"speaker": "bull", "beat": "cash", "line": "嗯。"},
                {"speaker": "bear", "beat": "occupied", "line": "存货 2.76 亿、应收 1.67 亿都压在账上。"},
                {"speaker": "bull", "beat": "shadow", "line": "所以真正要盯的是产能爬坡的实际产出。"},
            ],
            "sides": {"bull": "单一品类做到九成，说明产品力扎实", "bear": "客户集中就是命门"},
            "hook": "下一份财报的外销收入占比",
            "question": "你更信渠道还是产能？",
        }, ensure_ascii=False)

    def _annual_generator(self, response=None):
        # opening_gate: False —— 这些用例验的是骨架/互动字段的确定性回放，
        # 门禁会把 canned 开场判不合格并追加 arc_notes（2026-11-15），与被测行为无关。
        return DialogueGenerator({"dialogue": {"arc": "annual", "max_line_chars": 80, "opening_gate": False},
                                  "characters": {"bull": {"name": "新手"}, "bear": {"name": "老手"}}},
                                 runner=lambda argv, timeout: response or self._arc_response())

    def _full_data(self):
        """年报逐条所需的真实数据：主营构成（收入/毛利）+ 现金流与存货/应收。

        骨架只认"压平后的 payload"路径（f10.主营构成.明细 / financials.*），所以这里给
        stock_data 的原始形状，由 _compact_data 压平。缺数据的节拍会被正常剪枝——那是
        设计如此；这几个测试要验的恰恰是"数据齐了，骨架就该全须全尾地进 prompt"。
        """
        return {
            "code": "001216",
            "quote": {"name": "华瓷股份"},
            "f10": {"profile": {
                "主营业务": "色釉陶瓷的研发、生产与销售",
                "所属行业": "轻工制造-陶瓷",
                "主营构成": {"报告期": "2026-06-30", "明细": [
                    {"项目": "色釉陶瓷(产品)", "收入": "5.22亿", "收入占比(%)": "90.56", "毛利率(%)": "33.52"},
                    {"项目": "其他(产品)", "收入": "0.54亿", "收入占比(%)": "9.44", "毛利率(%)": "18.10"}]}}},
            "financials": {"报告期": "2026-06-30", "营业收入(亿元)": 5.76, "净利润(亿元)": 0.71,
                           "经营现金流(亿元)": 0.83, "存货(亿元)": 2.76, "应收账款(亿元)": 1.67},
        }

    def test_system_prompt_renders_the_chosen_arc_instead_of_a_fixed_mainline(self):
        generator = self._annual_generator()
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            generator.generate(self._full_data())
        system = generator._system_prompt()
        # 骨架的节拍与分工进了 prompt
        self.assertIn("本期骨架：年报逐条", system)
        for key in ("revenue", "margin", "cash", "occupied", "shadow"):
            self.assertIn(key, system)
        # 旧的固定主线（①…⑥）必须消失，否则模型还是会照着它写
        self.assertNotIn("①这门生意是什么", system)
        # 反套话与短回应许可
        self.assertIn("反套话", system)
        self.assertIn("咱们先看", system)   # 作为被禁止的套式被列出来
        self.assertIn("该长则长、该短则短", system)

    def test_user_prompt_carries_the_arc_order_and_interaction_fields(self):
        generator = self._annual_generator()
        message = generator._user_prompt(generator._compact_data(self._full_data()))
        self.assertIn("revenue→margin→cash→occupied→shadow", message)
        self.assertNotIn("整体按这条主线层层递进", message)
        for field in ("hook", "question", "sides"):
            self.assertIn(field, message)
        # 互动文案的红线要写在 prompt 里，不能等合规层事后擦
        self.assertIn("禁止询问买卖", message)
        self.assertIn("可验证的具体变量", message)

    def test_script_records_the_arc_beats_and_interaction_copy(self):
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._annual_generator().generate(self._full_data())
        self.assertEqual(script["arc"]["id"], "annual")
        self.assertEqual(script["arc"]["beats"], ["revenue", "margin", "cash", "occupied", "shadow", "closing"])
        self.assertEqual(script["hook"], "下一份财报的外销收入占比")
        self.assertEqual(script["question"], "你更信渠道还是产能？")
        self.assertEqual(script["sides"]["bull"], "单一品类做到九成，说明产品力扎实")
        self.assertEqual(script["sides"]["bear"], "客户集中就是命门")
        self.assertEqual(script["arc_notes"], [])

    def test_missing_interaction_fields_degrade_without_breaking(self):
        """模型没给 hook/question/sides 时不能抛错——只是片尾退化成原样。"""
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._annual_generator(response=self._response()).generate(self._full_data())
        self.assertEqual(script["hook"], "")
        self.assertEqual(script["question"], "")
        self.assertEqual(script["sides"], {"bull": "", "bear": ""})

    def test_beat_outside_the_arc_is_carried_forward_and_reported(self):
        """模型报了个骨架外的 beat：结构不能被它带乱，但偏差要留痕。"""
        response = json.dumps({"turns": [
            {"speaker": "bull", "beat": "revenue", "line": "收入结构先看主营构成。"},
            {"speaker": "bear", "beat": "生意本质", "line": "这个 beat 不在年报逐条里。"},
        ]}, ensure_ascii=False)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._annual_generator(response=response).generate(self._full_data())
        # 剔除程序追加的风险提示轮（closing），不参与 beat 断言
        body = [turn["beat"] for turn in script["turns"] if "股市有风险" not in turn["line"]]
        self.assertEqual(body, ["revenue", "revenue"])
        self.assertTrue(any("不在本期骨架内" in note for note in script["arc_notes"]))

    def test_beat_cannot_rewind_the_arc_order(self):
        response = json.dumps({"turns": [
            {"speaker": "bull", "beat": "cash", "line": "先跳到现金流。"},
            {"speaker": "bear", "beat": "revenue", "line": "又想回到收入结构。"},
        ]}, ensure_ascii=False)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._annual_generator(response=response).generate(self._full_data())
        # 剔除程序追加的风险提示轮（closing），不参与 beat 断言
        body = [turn["beat"] for turn in script["turns"] if "股市有风险" not in turn["line"]]
        self.assertEqual(body, ["cash", "cash"])
        self.assertTrue(any("回退了骨架顺序" in note for note in script["arc_notes"]))

    def test_short_reply_is_flagged_and_tolerated(self):
        """一句"嗯"也是合法的一轮：标成 short，交给渲染层跳过换图板。"""
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._annual_generator().generate(self._full_data())
        short = next(turn for turn in script["turns"] if turn["line"] == "嗯。")
        self.assertTrue(short["short"])
        self.assertFalse(script["turns"][0]["short"])   # 长台词不算短回应

    def test_forced_arc_that_lacks_data_still_falls_back_to_a_usable_arc(self):
        """配置强制一条骨架、这只票却没那份数据时，不能产出一个缺开场的空壳。"""
        generator = DialogueGenerator({"dialogue": {"arc": "peers"}, "characters": {}},
                                      runner=lambda argv, timeout: self._response())
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            generated = generator.generate({"code": "1", "quote": {"name": "平安银行"}})
        self.assertEqual(generated["arc"]["id"], "peers")   # 显式配置要被尊重
        self.assertTrue(generated["arc"]["forced"])
        self.assertTrue(generated["arc"]["pruned"], "缺数据的节拍要记录成被剪掉")


class OperatorMessageTests(unittest.TestCase):
    """-m/--message（dialogue.message）：本期提示词要进 prompt，也要留痕。

    它是「这期让模型多讲点什么」的入口，所以两件事都要能被核对：模型确实收到了
    它，而且它是**参考**而不是新的硬约束——不然后面的人没法解释"这期为什么不一样"，
    也没法判断某期内容跑偏到底是提示词要求的还是模型自己编的。
    """

    def _response(self):
        return json.dumps({"title": "t", "turns": [
            {"speaker": "bull", "beat": "生意本质", "line": "这家公司的收入大部分来自零售这条线，看业务结构比看行情有用。"},
            {"speaker": "bear", "beat": "行业追问", "line": "行业数据里海外收入还没披露到那么细，这一点只能如实说。"},
        ]}, ensure_ascii=False)

    def _generator(self, message: str) -> DialogueGenerator:
        return DialogueGenerator({"dialogue": {"message": message}},
                                 runner=lambda argv, timeout: self._response())

    def test_message_reaches_the_model_argument_and_the_prompt(self):
        calls = []
        generator = DialogueGenerator({"dialogue": {"message": "这期重点讲零售息差"}},
                                      runner=lambda argv, timeout: calls.append(argv) or self._response())
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            generator.generate({"code": "000001", "quote": {"name": "平安银行"}})

        sent = calls[0][calls[0].index("--message") + 1]
        self.assertIn("这期重点讲零售息差", sent)
        self.assertIn("本期额外提示", sent)

    def test_message_sits_before_the_data_json_and_only_once(self):
        """数据 JSON 仍留在提示最尾部：模型最后读到的是数据，不是操作者的提示词。"""
        prompt = DialogueGenerator({"dialogue": {"message": "这期重点讲零售息差"}})._user_prompt({"code": "1"})

        self.assertIn("这期重点讲零售息差", prompt)
        self.assertEqual(prompt.count("这期重点讲零售息差"), 1)
        self.assertLess(prompt.index("这期重点讲零售息差"), prompt.index("股票数据："))

    def test_message_declares_it_cannot_override_the_hard_rules(self):
        """提示词不是新约束：编数据、预测涨跌、给买卖建议一律照拦。"""
        prompt = DialogueGenerator({"dialogue": {"message": "多讲讲产能规划"}})._user_prompt({"code": "1"})

        self.assertIn("不改变前面那些硬性要求", prompt)
        self.assertIn("不编造数字与事件", prompt)
        self.assertIn("骨架节拍顺序、轮数与字数预算也照旧", prompt)

    def test_without_a_message_the_prompt_has_no_extra_section(self):
        prompt = DialogueGenerator()._user_prompt({"code": "1"})

        self.assertNotIn("本期额外提示", prompt)

    def test_multiline_message_keeps_its_lines_and_loses_the_fluff(self):
        generator = DialogueGenerator({"dialogue": {"message": "  第一条：重点讲零售  \n\n\t第二条：少提海外  "}})

        self.assertEqual(generator.config.message, "第一条：重点讲零售\n第二条：少提海外")
        self.assertIn("第一条：重点讲零售\n第二条：少提海外", generator._user_prompt({"code": "1"}))

    def test_overlong_message_is_capped_with_a_visible_marker(self):
        """误传一个大文件时不能把上下文挤爆，但截断必须留痕。"""
        message = DialogueGenerator({"dialogue": {"message": "讲" * 5000}}).config.message

        self.assertTrue(message.startswith("讲" * 100))
        self.assertTrue(message.endswith("已截断）"))
        self.assertLess(len(message), 4200)

    def test_message_is_written_into_the_script_for_audit(self):
        """审查页/结果 JSON 要能核对「这期让模型讲了什么」。"""
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._generator("这期重点讲零售息差").generate({"code": "000001", "quote": {"name": "平安银行"}})

        self.assertEqual(script["message"], "这期重点讲零售息差")

    def test_script_omits_the_key_when_no_message_was_given(self):
        """没用 --message 就不写这个键：默认路径的结果 JSON 不该多出一堆空字段。"""
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})

        self.assertNotIn("message", script)


class OpeningClosingTests(unittest.TestCase):
    """开场/收尾的吸引力约束（2026-09-29 复盘驱动）。

    复盘实锤：十期里七期收尾都是「那就看下一期/下一份财报……」——源头就是
    prompt 里那条收尾示例被模型当成了模板。prompt 是唯一的改造点，所以把
    「收尾句式必须换」与「开场三秒钩子」钉死在这里。
    """

    def test_closing_example_is_no_longer_a_fixed_formula(self):
        """旧示例「那就看下一份财报……」必须从 prompt 里消失。"""
        generator = DialogueGenerator()
        system = generator._system_prompt()
        message = generator._user_prompt({"code": "1"})

        self.assertNotIn("那就看下一份财报应收账款压不压得下来", system)
        self.assertNotIn("那就看下一份财报应收账款压不压得下来", message)
        self.assertIn("收尾句式每期必须换", message)
        self.assertIn("禁止再把「那就看下一", message)
        # 变量上屏、台词点到即可：收尾不替画面复述「下一期盯什么」
        self.assertIn("要盯的变量会打在片尾画面上", message)

    def test_opening_three_second_hook_is_required(self):
        system = DialogueGenerator()._system_prompt()

        self.assertIn("开场三秒", system)
        self.assertIn("第一句不超过 25 个字", system)
        self.assertIn("信息缺口", system)
        self.assertIn("不要用行业定性开场", system)


class DebateTensionTests(unittest.TestCase):
    """多空态度对立与正面交锋（2026-10-27 WAN-29）。

    用户反馈成片里「双方态度不够尖锐」，听下来像两个人各自把稿子念完。原来的
    提示词只要求「每轮是新信息」「两边真的对立」，从没要求过**接话**——于是
    "两段平行独白拼起来"完全合法，每轮单看还都合格。

    第二轮用户复述了要的感觉（「兴冲冲想买进去 / 冷静理性帮她把风险一条条拽住」），
    所以断言一律钉**行为**，不钉形容词：形容词（热情/冷静）压不住模型，写出来的
    东西才会。
    """

    def test_bull_leads_with_emotion_before_argument(self):
        """多头：情绪先于论证——先有反应和动作，再补理由；被打断时找补或嘴硬。"""
        system = DialogueGenerator()._system_prompt()

        self.assertIn("态度与交锋", system)
        self.assertIn("兴冲冲", system)
        self.assertIn("情绪先于论证", system)
        # 动作先于论证：给的是他自己的动作，不是结论；口头禅整句是禁用反例（2026-11-15）
        self.assertIn("措辞每期必须换新的", system)
        self.assertIn("禁止整句口头禅复读", system)
        self.assertNotIn("这价我先上车", system)
        # 被打断时不许立刻认同
        self.assertIn("找补或嘴硬", system)
        self.assertIn("认输只留给片尾那一处反转", system)
        # 允许抢话、允许半句话被打断
        self.assertIn("允许抢话", system)
        self.assertIn("半句话被打断", system)

    def test_bear_asks_one_concrete_question_then_dismantles(self):
        """空头：不抢话，先问一个很具体的问题，再逐条拆。"""
        system = DialogueGenerator()._system_prompt()

        self.assertIn("找茬", system)
        self.assertIn("不抢话", system)
        self.assertIn("你先说清楚这个毛利怎么算的", system)
        for dimension in ("估值撑不撑得住", "现金流跟不跟得上", "一次性的", "周期的哪个位置"):
            self.assertIn(dimension, system)
        # 全程不喊：把话递回去而不是把音量提上去
        self.assertIn("不喊不叫", system)
        self.assertIn("我不拦你，但你要知道", system)

    def test_collision_uses_the_other_side_of_the_same_data(self):
        """碰撞：用同一份数据里的另一面拆回去，且不许一方连续两轮没人质疑。"""
        system = DialogueGenerator()._system_prompt()

        self.assertIn("同一份数据里的另一面", system)
        self.assertIn("不许出现某一方连续两轮没人质疑", system)
        # 多头要反击，不是一被问就熄火
        self.assertIn("反击回来", system)

    def test_opening_turn_is_a_reaction_not_a_business_summary(self):
        """多头首轮由骨架指派成"反应 + 动作"，不是"说清生意"。

        WAN-29 第三轮：前两轮改的是"怎么说"，但首拍的指派本身就是一次 info-dump
        （"说清卖什么、用占比/毛利率当骨架"），模型照着写出来就是"先冷静陈述一遍"。
        这条钉住骨架侧：`_arc_section` 渲染出的开场要求必须带"反应 + 动作"。
        """
        system = DialogueGenerator()._system_prompt()

        self.assertIn("开场要求：", system)
        self.assertIn("看到本期那个好消息之后的反应 + 当场要有的动作", system)
        self.assertIn("禁止「先上车/先跟/先认」式整句口头禅", system)
        self.assertIn("不许在第一句讲", system)
        # 首拍 intent 也不许再是陈述式的"说清…用占比当骨架"
        self.assertIn("紧跟开场那个反应把生意讲清", system)
        self.assertNotIn("用主营构成里的真实占比和毛利率作为骨架", system)

    def test_numbers_must_be_used_not_read_aloud(self):
        """反裸报数：数字不许念完就过，必须被对方拿去用或质疑。

        这条同时是"每轮必须有新数字"的对冲：那条约束乘以单轮 80 字，模型的
        最省力解法就是「营收 12.3 亿，同比增长 18%」再换下一条——念了等于没讲。
        """
        system = DialogueGenerator()._system_prompt()
        message = DialogueGenerator()._user_prompt({"code": "1"})

        self.assertIn("反裸报数", system)
        self.assertIn("营收 12.3 亿，同比增长 18%", system)   # 被点名的反面样板
        self.assertIn("挂在动作、判断或情绪上", system)
        self.assertIn("某一轮一个数字都没有是允许的", system)
        # 数字规则归系统提示管，用户提示不再整段重复（2026-11-17 去重）
        self.assertIn("数字不是每轮的义务", system)

    def test_head_to_head_exchange_is_required(self):
        """必须引用对方原话/数字再反驳，并且禁止平行独白式的各说各话。"""
        system = DialogueGenerator()._system_prompt()

        self.assertIn("必须正面交锋", system)
        self.assertIn("平行独白", system)
        self.assertIn("点名复述", system)
        self.assertIn("引用→反驳→回击", system)
        # 至少两次往返，并且被点的一方要还手
        self.assertIn("至少两次", system)
        self.assertIn("还回去", system)

    def test_exchange_requirement_has_explicit_exceptions(self):
        """「接住对方」不能是全称量词（2026-10-27 review 阻塞项）。

        同一份 prompt 里还有两条相反要求：开场轮第一句就要 25 字内带数字
        （这时还没人说过话）、允许 ≤20 字的短回应轮（「嗯」「有道理」）。
        写成「每次发言都要」会自相矛盾，模型照字面满足的最省力方式就是每轮
        机械加「你刚才说……」——那是刚治掉的套话，还会被 sharpness 的
        opposing 口径奖励。所以钉死两件事：例外明写、全称量词不许回潮。
        """
        system = DialogueGenerator()._system_prompt()

        self.assertIn("除开场轮", system)
        self.assertIn("短回应", system)
        self.assertIn("实质发言", system)
        # 机械前缀本身也是套话，必须在同一处被点名禁止
        self.assertIn("不是一句固定前缀", system)
        self.assertNotIn("每次发言都要", system)
        self.assertNotIn("每一次发言都要", system)

    def test_at_least_one_reversal_with_a_real_cause(self):
        """至少一处观点反转/立场激变，且必须由具体数字掰过来，不许「你说得对」敷衍。"""
        system = DialogueGenerator()._system_prompt()

        self.assertIn("激变点", system)
        self.assertIn("观点反转", system)
        self.assertIn("改口", system)
        self.assertIn("具体的数字或事实", system)

    def test_tension_does_not_license_hype(self):
        """热不等于吹票：上头是他自己的动作，不许变成喊别人买。"""
        system = DialogueGenerator()._system_prompt()

        self.assertIn("热情不等于吹票", system)
        self.assertIn("不许承诺收益", system)
        # 「我先上车」只能是他自己的动作——这是本轮唯一新增的动作类表达，
        # 必须连同它的合规边界一起钉住，否则热情会被写成喊单。
        self.assertIn("他自己的动作", system)
        self.assertIn("不是叫观众买", system)
        # 仓位词分两档后果，两种都要写清（2026-10-27 第三轮 review 阻塞项）：
        # 加仓/减仓/清仓/建仓 会被 compliance 替换成中性词（「我先加仓」→
        # 「我先调整关注重点」），句子散掉；满仓/锁仓/底仓/梭哈 在台词层零拦截，
        # 会原样念出去当成喊单。写成"都会被合规层改散"是假话。
        self.assertIn("加仓／减仓／清仓／建仓", system)
        self.assertIn("满仓／锁仓／底仓／梭哈", system)
        self.assertIn("句子直接散掉", system)
        self.assertIn("根本没人拦", system)

    def test_user_prompt_repeats_the_tension_spec_next_to_the_data(self):
        """用户提示在数据旁收一次口，但细节交给系统提示、不整段重复。

        2026-11-17：user 与 system 大段重复同一批禁令，是「工业流水线感」的来源
        之一——模型读到两遍一模一样的「不许/必须」，只会更死板。现在 user 只留
        一句收口（点名引用系统提示的「态度与交锋」），机制细节全在 system 里。
        """
        message = DialogueGenerator()._user_prompt({"code": "1"})

        self.assertIn("态度与交锋", message)          # 点名引用，不是复制粘贴
        self.assertIn("态度分家", message)
        self.assertIn("由具体数字掰过来的观点反转", message)
        self.assertIn("分歧留到片尾", message)
        # 机制细节不再在 user 里整段重复——它们归 system 的「态度与交锋」
        self.assertNotIn("先接住对方刚说的原话或数字再反驳", message)
        self.assertNotIn("必须有一次由具体数字掰过来的观点反转", message)
        self.assertNotIn("除开场轮和几个字的短回应之外", message)


class RiskExchangeTests(unittest.TestCase):
    """片尾风险提示轮（2026-11-15 第三版）：一轮一句、插在内容收束之前。

    ①两个锚点同轮保留、一位角色说完——不再是「一人一句接力」（2026-11-15
    用户反馈「听多了有点反感这个结尾」，两轮接力形态退役）；②风险轮在倒二位，
    节目的最后一句话是内容收束，不是免责声明；③措辞按个股特征（行业/主营/
    股名）从模板池挑，按 (代码, 日期) 稳定分散——同票同日可复现、不同票不撞形。
    """

    def _generator(self, dialogue_config=None):
        return DialogueGenerator({"dialogue": {"max_line_chars": 80, **(dialogue_config or {})},
                                  "characters": {"bull": {"name": "新手"}, "bear": {"name": "老手"}}},
                                 runner=lambda argv, timeout: json.dumps({"title": "t", "turns": [
                                     {"speaker": "bull", "line": "主营是色釉陶瓷，九成收入来自这一块。"},
                                     {"speaker": "bear", "beat": "margin", "line": "客户集中就是命门。"}]},
                                     ensure_ascii=False))

    def test_exchange_is_one_short_turn_before_the_content_close(self):
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._generator().generate({"code": "000001", "quote": {"name": "平安银行"}})
        risk_turn, closing = script["turns"][-2], script["turns"][-1]
        # 一轮一句、双锚点同轮；最后一轮是内容收束，不是免责声明
        self.assertIn("股市有风险", risk_turn["line"])
        self.assertIn("投资需谨慎", risk_turn["line"])
        self.assertIn("客户集中就是命门", closing["line"])
        # 说话人与最后一轮（bear 的收束）对调：提醒风险的换人说
        self.assertEqual(risk_turn["speaker"], "bull")
        self.assertEqual(closing["speaker"], "bear")
        self.assertEqual(risk_turn["beat"], "closing")
        self.assertTrue(risk_turn["short"], "一句话的提示不该重画图板")
        self.assertEqual(risk_turn["emotion"], "平述")
        self.assertEqual(script["risk_exchange"]["line"], risk_turn["line"])
        self.assertEqual(script["char_count"], sum(len(t["line"]) for t in script["turns"]))

    def test_exchange_can_be_disabled_by_config(self):
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = self._generator({"risk_exchange": False}).generate(
                {"code": "000001", "quote": {"name": "平安银行"}})
        self.assertEqual(script["turns"][-1]["line"], "客户集中就是命门。")
        self.assertNotIn("risk_exchange", script)
        self.assertFalse(any("股市有风险" in turn["line"] for turn in script["turns"]))

    def test_exchange_varies_with_stock_traits(self):
        """有行业/主营数据时特征模板够格上场；没有数据就退回通用池。"""
        from stocktalk.modules.risk_exchange import EXCHANGES, build
        with_industry = {"code": "001216", "quote": {"name": "华瓷股份"},
                         "f10": {"所属行业": "轻工制造-陶瓷",
                                 "主营构成": {"明细": [{"项目": "色釉陶瓷(产品)", "收入占比(%)": "90.56"}]}}}
        chosen = build(with_industry, code="001216", day="2026-10-08")
        self.assertIn(chosen["id"], {"industry", "item", "name",
                                     "generic-ledger", "generic-numbers", "generic-fork"})
        self.assertIn("股市有风险", chosen["line"])
        self.assertIn("投资需谨慎", chosen["line"])
        # 同票同日可复现
        self.assertEqual(chosen, build(with_industry, code="001216", day="2026-10-08"))
        # 裸数据（连股名都没有）也能兜底出一条
        bare = build({"code": "1"}, code="1", day="2026-10-08")
        self.assertTrue(bare["id"].startswith("generic"))
        # 通用池无数据依赖：保证任何 payload 都至少有一条合格候选
        self.assertTrue(all(e.needs == () or e.needs for e in EXCHANGES))

    def test_prompt_declares_takeaway_knowledge_and_reserves_the_risk_line(self):
        message = DialogueGenerator()._user_prompt({"code": "000001"})
        self.assertIn("获得感", message)
        self.assertIn("行业门道", message)
        self.assertIn("看财报的方法", message)
        self.assertIn("公司价值", message)
        self.assertIn("至少覆盖两类", message)
        # 风险提示是程序追加的，模型写进台词就会撞车
        self.assertIn("插在收尾之前", message)


if __name__ == "__main__":
    unittest.main()

    def test_emotion_passes_through_and_falls_back(self):
        """emotion 在词表内原样透传；词表外/缺省回落「平述」并留痕。"""
        response = json.dumps({"title": "t", "turns": [
            {"speaker": "bull", "line": "第一句。", "emotion": "惊叹"},
            {"speaker": "bear", "line": "第二句。", "emotion": "胡说的"},
            {"speaker": "bull", "line": "第三句。"},
        ]}, ensure_ascii=False)
        generator = DialogueGenerator(runner=lambda argv, timeout: response)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})
        turns = script["turns"]
        self.assertEqual(turns[0]["emotion"], "惊叹")
        self.assertEqual(turns[1]["emotion"], "平述")
        self.assertEqual(turns[2]["emotion"], "平述")
        self.assertTrue(any("emotion" in note for note in script["arc_notes"]))

    def test_prompt_declares_the_emotion_vocabulary(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        system = generator._system_prompt()
        message = generator._user_prompt({"code": "000001"})
        self.assertIn("emotion", system)
        self.assertIn("反驳/质疑/惊叹/顿悟/坚守/平述", system)
        self.assertIn("反驳/质疑/惊叹/顿悟/坚守/平述", message)

    def test_prompt_contains_the_delayed_reveal_rule(self):
        """延迟揭晓：最强反差 60%-75% 处揭晓，且不许夸大数据。"""
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        system = generator._system_prompt()
        self.assertIn("叙事铺排", system)
        self.assertIn("60%-75%", system)
        self.assertIn("不许为了戏剧性夸大、预判或编造任何数字", system)

    def test_spotlight_is_normalized_and_falls_back(self):
        """spotlight：label/value 清洗透传；结构不对/缺字段回落 None（画面不硬凑）。"""
        response = json.dumps({"title": "t", "turns": [
            {"speaker": "bull", "line": "第一句。"}],
            "spotlight": {"label": " 经营现金流 ", "value": "毛利率38%→31%"}},
            ensure_ascii=False)
        generator = DialogueGenerator(runner=lambda argv, timeout: response)
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script = generator.generate({"code": "000001", "quote": {"name": "平安银行"}})
        self.assertEqual(script["spotlight"], {"label": "经营现金流", "value": "毛利率38%→31%"})

        empty = DialogueGenerator(runner=lambda argv, timeout: json.dumps({"turns": [{"speaker": "bull", "line": "x"}]}))
        with patch("stocktalk.modules.providers.bailian_chat.shutil.which", return_value="bl"):
            script2 = empty.generate({"code": "000001", "quote": {"name": "平安银行"}})
        self.assertIsNone(script2["spotlight"])

    def test_spotlight_is_never_cut_inside_a_number(self):
        """2026-11-11 603083：`净利润7.61亿→现金流-16.5亿` 被硬切成「现金流-16.」，
        封面与首帧印着一个断掉的负号。裁字可以，切数字不行。"""
        clipped = clip_spotlight_value("净利润7.61亿→现金流-16.5亿")

        self.assertEqual(clipped, "7.61亿→现金流-16.5亿")
        self.assertLessEqual(len(clipped), SPOTLIGHT_VALUE_LIMIT)
        # 箭头后的对比数字必须完整（含符号与单位）
        self.assertTrue(clipped.endswith("现金流-16.5亿"))

    def test_spotlight_short_value_is_left_alone(self):
        self.assertEqual(clip_spotlight_value("毛利率38%→31%"), "毛利率38%→31%")
        self.assertEqual(clip_spotlight_value("净利率47.07%"), "净利率47.07%")

    def test_spotlight_without_arrow_still_avoids_splitting_numbers(self):
        clipped = clip_spotlight_value("存货512亿相当于半年的存货周转天数")
        self.assertLessEqual(len(clipped), SPOTLIGHT_VALUE_LIMIT)
        self.assertFalse(clipped.endswith("."))     # 不能停在「512.」这种半截数字上
        self.assertTrue(clipped.startswith("存货512亿"))

    def test_prompt_declares_the_spotlight_field(self):
        generator = DialogueGenerator(runner=lambda argv, timeout: self._response())
        message = generator._user_prompt({"code": "000001"})
        self.assertIn("spotlight", message)
        self.assertIn("禁止换算、推算或暗示涨跌方向", message)
