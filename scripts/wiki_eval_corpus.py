"""Synthetic corpus and query cases shared by Wiki search evaluation and tests."""

from __future__ import annotations

from pathlib import Path

DOCUMENTS = {
    "Library/Research/双链.md": "---\naliases: [双向链接, bi-directional links]\ntags: [知识组织]\n---\n# 双链\n\n## Key note\n双链让笔记之间的关系可追踪。\n\n## 来源核验\n双链支持来源核验，反向关联从索引得到。\n",
    "Library/Research/学习方法.md": "# 学习方法\n\n"
    + "练习应该配合反馈。\n" * 1800
    + "\n## 检索练习的条件\nRetrieval practice improves retention when feedback follows recall.\n检索练习需要延迟反馈。\n",
    "Library/Research/机器学习.md": "---\naliases: [SSL, 自监督学习]\n---\n# Self-supervised learning\n\n自监督学习使用数据自身构造监督信号。\n",
    "Library/Research/人机交互.md": "---\naliases: [HCI, human-computer interaction]\n---\n# 人机交互\n\nHCI 研究交互中的可用性。\n",
    "Library/Research/泛泛关联.md": "# 一般笔记\n学习、数学、AI 与双向。没有具体研究关系。\n",
    "Library/Research/噪声.md": "# 双字与链条\n双字不是双链。研究时不要只看链条。\n",
    "Library/Me/information.md": "# 个人信息\n用户的职业是合成测试工程师。\n",
    "Codex Skills/demo/SKILL.md": "# 双链\n双链工具的操作说明。\n",
}

CASES = [
    ("双链", "Library/Research/双链.md"),
    ("双链如何核验来源？", "Library/Research/双链.md"),
    ("双向链接", "Library/Research/双链.md"),
    ("bi-directional links", "Library/Research/双链.md"),
    ("Retrieval practice", "Library/Research/学习方法.md"),
    ("检索练习需要什么反馈？", "Library/Research/学习方法.md"),
    ("自监督学习", "Library/Research/机器学习.md"),
    ("SSL", "Library/Research/机器学习.md"),
    ("self supervised learning", "Library/Research/机器学习.md"),
    ("HCI 的可用性", "Library/Research/人机交互.md"),
    ("HCI可用性", "Library/Research/人机交互.md"),
    ("HCI的可用性", "Library/Research/人机交互.md"),
    ("human-computer interaction", "Library/Research/人机交互.md"),
    ("Library/Research/学习方法.md", "Library/Research/学习方法.md"),
]


def populate(vault: Path) -> None:
    for relative, content in DOCUMENTS.items():
        path = vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
