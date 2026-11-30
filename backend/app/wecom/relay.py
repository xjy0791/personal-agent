"""把复杂问题经邮件转给 AWS Quick。

Quick 那边建了一个“收到邮件就运行私人助理”的自动任务（只接受专用发件邮箱发来的邮件），
私人助理回答后调用 wecom_send(request_id=…) 把答案写回发件箱，再由桥接程序发回企业微信。

邮件只经过：你的邮箱服务商（163 / QQ）→ AWS Quick。发件邮箱请专门新开一个，只做这一件事。
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage

from app.config import settings
from app.utils import fmt_now

log = logging.getLogger("app.wecom.relay")

SUBJECT_PREFIX = "[私人助理·企业微信]"
QUESTION_MAX = 4000


class RelayError(Exception):
    pass


def configured() -> bool:
    return all(x.strip() for x in (settings.RELAY_SMTP_USER, settings.RELAY_SMTP_PASSWORD, settings.RELAY_TO))


def build_message(rid: str, question: str, *, channel: str = "企业微信", tool: str = "wecom_send") -> EmailMessage:
    q = question.strip()[:QUESTION_MAX]
    msg = EmailMessage()
    msg["From"] = settings.RELAY_SMTP_USER.strip()
    msg["To"] = settings.RELAY_TO.strip()
    msg["Subject"] = f"[私人助理·{channel}] {rid} {q[:30]}"
    msg.set_content(
        f"来源：{channel}\n"
        f"请求编号：{rid}\n"
        f"提问时间：{fmt_now()}\n\n"
        "问题：\n"
        f"{q}\n\n"
        "——\n"
        f"请按你的指令回答这个问题。回答完成后调用一次 {tool}，request_id 填 {rid}，"
        f"content 为完整答案（不超过 3000 字），把答案发回{channel}。"
    )
    return msg


def _send_sync(msg: EmailMessage) -> None:
    host, port = settings.RELAY_SMTP_HOST.strip(), int(settings.RELAY_SMTP_PORT)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) as s:
            s.login(settings.RELAY_SMTP_USER.strip(), settings.RELAY_SMTP_PASSWORD.strip())
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ctx)
            s.login(settings.RELAY_SMTP_USER.strip(), settings.RELAY_SMTP_PASSWORD.strip())
            s.send_message(msg)


Sender = Callable[[EmailMessage], None]
_sender: Sender = _send_sync  # 测试中替换


async def send(rid: str, question: str, *, channel: str = "企业微信", tool: str = "wecom_send") -> None:
    if not configured():
        raise RelayError("还没有配置邮件转发（RELAY_SMTP_USER / RELAY_SMTP_PASSWORD / RELAY_TO）")
    msg = build_message(rid, question, channel=channel, tool=tool)
    try:
        await asyncio.to_thread(_sender, msg)
    except smtplib.SMTPAuthenticationError as e:
        raise RelayError("发件邮箱登录失败：请检查授权码（不是登录密码），并确认已开启 SMTP 服务") from e
    except (smtplib.SMTPException, OSError) as e:
        raise RelayError(f"邮件发送失败：{e!r}"[:200]) from e
    log.info("已转给 Quick：%s", rid)
