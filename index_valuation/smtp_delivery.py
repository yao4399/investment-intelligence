"""Direct authenticated SMTP. TLS is mandatory; credentials never enter logs/argv."""

import datetime as dt
from email.message import EmailMessage
from email import policy
from email.utils import format_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import stat

ADDRESS = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class SMTPDeliveryError(RuntimeError):
    def __init__(self, category, uncertain=False):
        super().__init__(category)
        self.uncertain = uncertain


def validate_config(config):
    if config.get("transport") != "smtp":
        raise ValueError("请在邮件设置中配置 SMTP 发信账号")
    for field in ("sender", "recipient"):
        if not ADDRESS.fullmatch(str(config.get(field) or "")):
            raise ValueError("请填写有效的发件邮箱和收件邮箱")
    host = str(config.get("smtp_host") or "")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host) or "." not in host:
        raise ValueError("SMTP 服务器地址无效")
    if config.get("smtp_security") not in {"ssl", "starttls"}:
        raise ValueError("SMTP 必须使用 SSL 或 STARTTLS")
    port = int(config.get("smtp_port") or 0)
    if not 1 <= port <= 65535:
        raise ValueError("SMTP 端口无效")
    if config.get("username", config["sender"]) != config["sender"]:
        raise ValueError("当前仅支持与登录账号一致的发件地址")


def read_password(config):
    path = Path(str(config.get("credential_file") or ""))
    # O_NOFOLLOW closes the symlink race; only owner-private regular files qualify.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("邮件授权码文件必须仅当前用户可读写")
            if info.st_size > 4096:
                raise ValueError("邮件授权码文件无效")
            value = json.load(handle)
    except (OSError, json.JSONDecodeError):
        raise ValueError("请在软件邮件设置中保存应用专用密码") from None
    if not isinstance(value, dict) or value.get("sender") != config["sender"] or not value.get("password"):
        raise ValueError("请为当前发件账号重新保存应用专用密码")
    return str(value["password"])


class SMTPTransport:
    direct_submission = True

    def __init__(self, config):
        validate_config(config)
        self.config = config
        self.password = read_password(config)
        self.timeout = min(60, max(5, int(config.get("timeout_seconds") or 20)))

    def _connect(self):
        client = None
        try:
            context = ssl.create_default_context()
            if self.config["smtp_security"] == "ssl":
                client = smtplib.SMTP_SSL(self.config["smtp_host"], int(self.config["smtp_port"]),
                                          timeout=self.timeout, context=context)
                client.ehlo()
            else:
                client = smtplib.SMTP(self.config["smtp_host"], int(self.config["smtp_port"]), timeout=self.timeout)
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
            client.login(self.config["sender"], self.password)
            return client
        except Exception as exc:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            # Server reply text can contain credential material. Keep only category/code.
            category = "SMTP登录失败：请检查应用专用密码" if isinstance(exc, smtplib.SMTPAuthenticationError) else "SMTP连接失败：请检查网络、服务器和TLS设置"
            raise SMTPDeliveryError(category) from None

    def check_connection(self):
        client = self._connect()
        try:
            code, _ = client.noop()
            if code != 250:
                raise SMTPDeliveryError("SMTP连接检查失败")
        except SMTPDeliveryError:
            raise
        except Exception:
            raise SMTPDeliveryError("SMTP连接检查失败") from None
        finally:
            try:
                client.close()
            except Exception:
                pass

    def send(self, subject, body, message_id, *, html_body=None):
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = self.config["sender"]
        message["To"] = self.config["recipient"]
        message["Subject"] = subject
        message["Date"] = format_datetime(dt.datetime.now(dt.timezone.utc))
        message["Message-ID"] = message_id
        message.set_content(body)
        if html_body:
            message.add_alternative(html_body, subtype="html")
        wire = message.as_bytes()
        client = self._connect()
        data_started = False
        try:
            code, _ = client.mail(self.config["sender"])
            if code != 250:
                raise SMTPDeliveryError("SMTP服务器拒绝发件地址")
            code, _ = client.rcpt(self.config["recipient"])
            if code not in {250, 251}:
                raise SMTPDeliveryError("SMTP服务器拒绝收件地址")
            data_started = True
            code, _ = client.data(wire)
            if code != 250:
                raise SMTPDeliveryError("SMTP服务器拒绝邮件正文")
            # A later QUIT failure must not overturn this confirmed acceptance.
            return "accepted_by_smtp_server"
        except smtplib.SMTPDataError:
            raise SMTPDeliveryError("SMTP服务器拒绝邮件正文") from None
        except SMTPDeliveryError:
            raise
        except Exception:
            raise SMTPDeliveryError("SMTP发送中断：交付结果待核对" if data_started else "SMTP提交前连接中断", uncertain=data_started) from None
        finally:
            try:
                client.close()
            except Exception:
                pass


def message_id(config, key):
    seed = key + ":" + config["sender"] + ":" + config["recipient"]
    return "<iv.%s@%s>" % (hashlib.sha256(seed.encode()).hexdigest()[:32], config["sender"].split("@")[1])
