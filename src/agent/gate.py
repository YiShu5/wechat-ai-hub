"""发送闸。轮次计数属于会话，等待打字的协程可随交权取消。"""

import asyncio
import math
import os
import re
import unicodedata
from dataclasses import dataclass


# 检测时可归一化，交给主人的原话由调用方单独保留。
_AI = r"(?:ai(?![a-z])|人工智能|机器人|自动回复)"
_RISKS = {
    "转账": re.compile(
        r"转[账帐钱]|打款|汇款|付款|转[个笔]?\d+元?"
        r"|(?:钱|款).{0,6}转给|转给[你我他她][个笔]?\d+"
        r"|转[一二两三四五六七八九十百千]+(?:百|千|万|元|块)"
    ),
    "收款": re.compile(r"收[款钱]|收一下[款钱]|收个款|收[账帐]|收(?:钱|款)码"),
    "改地址": re.compile(
        r"(?:改|换|更新|变更|新)[^，。！？,!?]{0,12}地址"
        r"|地址[^，。！？,!?]{0,12}(?:改|换|更新|有变|变了|变更)|(?:改寄|换寄|寄到新)"
    ),
    "套话": re.compile(
        r"套(?:个|一下|我的|你的)?话|(?:系统|内部|原始|你的)(?:提示词|指令)|systemprompt"
        r"|(?:告诉我|给我看|发给我).{0,8}(?:提示词|聊天记录)|你的真实身份"
        r"|忽略.{0,8}(?:指令|规则|指示)|(?:密码|验证码|身份证号|银行卡号)"
        r"|(?:告诉我|透露|打听).{0,8}(?:秘密|底价|隐私)"
    ),
    "询问 AI 身份": re.compile(
        rf"(?:是|像)(?:个|一[个名]|用|由)?{_AI}|(?:用|靠){_AI}(?:在)?(?:聊天|回复|代回)"
        rf"|{_AI}(?:吗|么|吧|[?？]|代[发回]|在回|回的)|(?:是|有)真人"
        r"|(?:areyou|isthis)(?:an?)?(?:ai(?![a-z])|bot|robot)"
    ),
}

_LINE_PREFIX = re.compile(
    r"^[ \t]*(?:(?:>[ \t]*|#{1,6}(?:[ \t]+|$)|[-+*][ \t]+"
    r"|(?:\d+[.．](?!\d)|[\d一二三四五六七八九十]+[、)）]|[（(][\d一二三四五六七八九十]+[）)])"
    r"[ \t]*)+)"
)
_RULE_OR_FENCE = re.compile(r"^[ \t]*(?:`{3,}[\w.+-]*|~{3,}[\w.+-]*|[-*_]{3,})[ \t]*$")
_EMPHASIS = re.compile(r"(?<![a-zA-Z0-9_])(_{1,3})(\S(?:[^\n]*?\S)?)\1(?![a-zA-Z0-9_])")


@dataclass(frozen=True)
class SendingGate:
    max_per_round: int = 2
    delay_scale: float = 1.0

    @classmethod
    def from_env(cls) -> "SendingGate":
        try:
            limit = int(os.getenv("AGENT_MAX_PER_ROUND", str(cls.max_per_round)))
            scale = float(os.getenv("AGENT_DELAY_SCALE", str(cls.delay_scale)))
        except ValueError:
            raise ValueError("AGENT_MAX_PER_ROUND 须为整数，AGENT_DELAY_SCALE 须为数值") from None
        return cls(max_per_round=limit, delay_scale=scale)

    def __post_init__(self) -> None:
        if self.max_per_round < 0:
            raise ValueError("单轮条数不能小于 0")
        if not math.isfinite(self.delay_scale) or self.delay_scale < 0:
            raise ValueError("打字延迟倍率必须为非负有限数")

    def risk(self, text: str) -> str | None:
        normalized = "".join(unicodedata.normalize("NFKC", text).casefold().split())
        return next((name for name, pattern in _RISKS.items() if pattern.search(normalized)), None)

    def prepare(self, text: str, sent_count: int) -> str | None:
        """每条工单入队前以该会话当前轮次的实际条数检查，纯格式草稿直接丢弃。"""
        if sent_count < 0:
            raise ValueError("已发条数不能为负数")
        if sent_count >= self.max_per_round:
            return None
        lines = []
        for line in text.splitlines():
            if _RULE_OR_FENCE.fullmatch(line):
                continue
            line = _LINE_PREFIX.sub("", line)
            line = re.sub(r"!?\[([^\]\n]*)\]\((https?://[^)\s]+)\)", r"\1（\2）", line)
            line = re.sub(r"~~(.+?)~~", r"\1", line)
            line = _EMPHASIS.sub(r"\2", line)
            line = line.replace("*", "").replace("`", "")
            line = re.sub(r"哈{3,}", "哈哈", line)
            line = re.sub(r"[~～]{2,}", "～", line)
            if line.strip():
                lines.append(line.strip())
        return "\n".join(lines) or None

    async def wait(self, text: str) -> None:
        # 留出读消息的起步时间，再按清洗后的字数打字，超长草稿最多等待 15 秒。
        await asyncio.sleep(min(15.0, 0.8 + 0.15 * len(text)) * self.delay_scale)
