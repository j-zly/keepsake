# /// script
# requires-python = ">=3.12"
# ///
"""迷你样例数据集工厂（tests 共用；自造 3 题迷你 JSON，不依赖 15MB 真数据）。"""

from __future__ import annotations

import json
from pathlib import Path

# 3 题：1 弃权题（_abs，无 has_answer 轮）+ 2 检索题
# （single-session-user + multi-session，题型各一个，覆盖 metrics 分组）
MINI_QUESTIONS = [
    {
        "question_id": "mini_q1",
        "question": "What is Anna's favorite fruit?",
        "answer": "banana",
        "question_type": "single-session-user",
        "question_date": "2023/05/20 (Sat) 09:15",
        "haystack_session_ids": ["s1", "s2"],
        "haystack_dates": ["2023/04/10 (Mon) 17:50", "2023/05/20 (Sat) 09:15"],
        "haystack_sessions": [
            [
                {"role": "user",
                 "content": "I like hiking and photography. My camera is a Nikon Z6.",
                 "has_answer": False},
                {"role": "assistant",
                 "content": "Nice gear! Where do you usually hike?",
                 "has_answer": False},
            ],
            [
                {"role": "user",
                 "content": "By the way, my favorite fruit is banana.",
                 "has_answer": True},
                {"role": "assistant",
                 "content": "Bananas are a great source of potassium!",
                 "has_answer": False},
            ],
        ],
        "answer_session_ids": ["s2"],
    },
    {
        "question_id": "mini_q2",
        "question": "Which project did Bob finish in March?",
        "answer": "the data pipeline",
        "question_type": "multi-session",
        "question_date": "2023/06/01 (Thu) 10:00",
        "haystack_session_ids": ["s1", "s2", "s3"],
        "haystack_dates": ["2023/01/13 (Fri) 14:05", "2023/03/14 (Tue) 08:30",
                           "2023/06/01 (Thu) 09:00"],
        "haystack_sessions": [
            [
                {"role": "user",
                 "content": "This quarter I am working on the data pipeline project.",
                 "has_answer": False},
                {"role": "assistant", "content": "Great, tell me about the scope.",
                 "has_answer": False},
            ],
            [
                {"role": "user",
                 "content": "Good news: I finished the data pipeline in March.",
                 "has_answer": True},
                {"role": "assistant", "content": "Congratulations!", "has_answer": False},
            ],
            [
                {"role": "user",
                 "content": "Now I started a new project about dashboards.",
                 "has_answer": False},
                {"role": "assistant", "content": "Sounds interesting.", "has_answer": False},
            ],
        ],
        "answer_session_ids": ["s2"],
    },
    {
        "question_id": "mini_q3_abs",
        "question": "What is Carol's phone number?",
        "answer": "Sorry, there is no relevant information in the conversations.",
        "question_type": "multi-session",
        "question_date": "2023/07/10 (Mon) 11:11",
        "haystack_session_ids": ["s1"],
        "haystack_dates": ["2023/07/01 (Sat) 16:00"],
        "haystack_sessions": [
            [
                {"role": "user",
                 "content": "I prefer window seats on flights.",
                 "has_answer": False},
                {"role": "assistant", "content": "Noted!", "has_answer": False},
            ],
        ],
        "answer_session_ids": [],
    },
]


def write_mini_dataset(path: str | Path) -> Path:
    """把迷你样例写成 JSON 文件（形状与官方一致），返回路径。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(MINI_QUESTIONS, ensure_ascii=False, indent=1),
                 encoding="utf-8")
    return p
