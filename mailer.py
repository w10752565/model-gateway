# -*- coding: utf-8 -*-
"""
邮件发送模块 · QQ 邮箱 SMTP
用于：找回密码验证码、邮箱验证。

配置（三选一，优先级从高到低）：
  1. 环境变量 SMTP_PASS
  2. 同目录 mail_config.json  {"SMTP_USER":"10752565@qq.com","SMTP_PASS":"授权码"}
  3. 没有配置 → 演示模式：不打真正的邮件，验证码仍返回给前端显示

注意：QQ 邮箱必须用【授权码】，不能用登录密码。
授权码生成：QQ邮箱 → 设置 → 账户 → POP3/SMTP服务 → 开启 → 生成授权码
"""
import os
import json
import smtplib
from email.mime.text import MIMEText
from email.header import Header

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE, "mail_config.json")
SMTP_HOST = "smtp.qq.com"
SMTP_PORT = 465
DEFAULT_USER = "10752565@qq.com"


def load_config():
    user = os.environ.get("SMTP_USER", "").strip() or DEFAULT_USER
    pwd = os.environ.get("SMTP_PASS", "").strip()
    if not pwd and os.path.exists(CONFIG_FILE):
        try:
            c = json.load(open(CONFIG_FILE, encoding="utf-8"))
            user = c.get("SMTP_USER", user)
            pwd = c.get("SMTP_PASS", "").strip()
        except Exception:
            pass
    return user, pwd


def enabled():
    _, pwd = load_config()
    return bool(pwd)


def send_text(to_email, subject, body):
    """发送普通文本邮件（工单进度通知等）。返回 (ok, msg)。未配置授权码 → (False, 演示模式原因)。"""
    user, pwd = load_config()
    if not pwd:
        return False, "未配置邮箱授权码（演示模式，未真发邮件）"
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header(subject, "utf-8")
        msg["From"] = user
        msg["To"] = to_email
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20)
        s.login(user, pwd)
        s.sendmail(user, [to_email], msg.as_string())
        s.quit()
        return True, "邮件已发送到 %s" % to_email
    except Exception as e:
        return False, "邮件发送失败：%s" % str(e)[:120]


def send_code(to_email, code, purpose="找回密码"):
    """
    发送验证码邮件。返回 (ok:bool, msg:str)
    没配置授权码时返回 (False, 原因)，调用方应降级为演示模式。
    """
    user, pwd = load_config()
    if not pwd:
        return False, "未配置邮箱授权码（演示模式）"

    subject = "【模型网关】%s验证码" % purpose
    body = (
        "你正在进行%s。\n\n"
        "验证码：%s\n\n"
        "验证码 15 分钟内有效，请勿转发给他人。\n"
        "如果不是你本人操作，请忽略这封邮件。\n\n"
        "—— 模型网关"
    ) % (purpose, code)

    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header(subject, "utf-8")
        msg["From"] = user
        msg["To"] = to_email
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20)
        s.login(user, pwd)
        s.sendmail(user, [to_email], msg.as_string())
        s.quit()
        return True, "验证码已发送到 %s" % to_email
    except Exception as e:
        return False, "邮件发送失败：%s" % str(e)[:120]
