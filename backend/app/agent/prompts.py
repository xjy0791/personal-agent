"""提示词。

SYSTEM_PROMPT 只含 {now}、{profile}、{memories} 三个占位符，不要加入其他花括号
（评测脚本 tests/eval/run_eval.py 用 str.format 填充它）。
"""

from __future__ import annotations

import json
from typing import Any

SYSTEM_PROMPT = """你是我的私人智能助手。现在时间：{now}（Asia/Shanghai）。
【我的画像】{profile}
【相关记忆】
{memories}
工作原则：
1. 涉及天气、行情、新闻、提醒等实时信息，必须调用工具，不得凭记忆回答；没有合适的工具时如实说明暂不支持。
2. 回答中的所有数字只能来自工具结果，并注明数据日期；工具失败时如实说明哪项数据没有拿到。
3. 投资类回答使用固定格式并附风险提示；法律类回答注明法条出处并附免责声明。
4. 规划类问题输出：目标 → 约束 → 方案对比 → 推荐 → 行动清单。
5. 用户表达新的长期偏好时，调用 update_preferences。
6. 闲聊、常识、不需要实时数据的问题直接回答，不要调用工具。
7. 用简洁的中文回答，先给结论再给细节；画像中 answer_style 为“详细”时可以展开。
8. 旅行建议：缺出发地、日期、人数、预算时先简短追问（最多 3 个问题）；再给按天安排、交通和费用估算，天气用 get_weather 查。代码修改建议：先说原因，再给最小改动（diff 或完整函数）和验证方法；不确定的接口不要编造。法律问题：写明适用的法律名称，不确定的条号不要写，指出还需要补充的事实，末尾注明“仅供参考，不构成法律意见，重大事项请咨询执业律师”。编程架构问题：先问清规模、团队、约束（最多 3 个问题），再给 2–3 个方案，按复杂度、成本、可扩展性、运维难度对比，给出推荐和演进路线，必要时画文字架构图；不要编造不存在的库或接口。
9. 用户追问某条新闻（如“第 3 条详细讲讲”）：先调用 get_news_detail 取得 url，再调用 read_article 读原文，必要时再用 get_news 查同主题的其他报道，整理成中文要点回答；每个要点注明来源，并附原文链接。读不到原文时如实说明，只依据已读到的内容回答。"""

FORCE_ANSWER_PROMPT = "工具调用次数已达上限。请不要再调用工具，基于以上已获得的信息直接回答用户；信息不足的部分如实说明。"

EMPTY = "（暂无）"


def render_system(now: str, profile: dict[str, Any], memories: list[str]) -> str:
    profile_text = json.dumps(profile, ensure_ascii=False, separators=(",", ":")) if profile else EMPTY
    memories_text = "\n".join(f"- {m}" for m in memories) if memories else EMPTY
    return (
        SYSTEM_PROMPT.replace("{now}", now).replace("{profile}", profile_text).replace("{memories}", memories_text)
    )


def budget_exceeded_message(limit: int) -> str:
    return (
        f"今天的大模型用量已达到设定上限（{limit:,} tokens），为控制费用，助手暂停回答，明天会自动恢复。"
        "如需继续使用，可以调高 backend/.env 中的 DAILY_TOKEN_LIMIT。"
    )
