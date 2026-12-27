"""
通道权限、回环路由与入参校验。公共入口均须在读写业务数据前判定。
日期: 2026-12-27
2026-12-27 M2 分离管理、上报和 QQ 只读权限。
"""
import hmac
import re

from core.config import settings


class ChannelError(Exception):
    """可以向上层返回的通道错误，不携带敏感请求体。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def can_use_tools(oid: str) -> bool:
    """用户授权与收通知是两件事。仅精确匹配个人对象，禁止通道对象转派。"""
    allowed = {part.strip() for part in settings.channel_allowed_qq.split(",")}
    return bool(settings.channel_enable and isinstance(oid, str) and oid.isascii()
                and oid.isdigit() and oid in allowed)


def authenticated(supplied: str, role: str) -> bool:
    """已有面板令牌只作管理。插件持独立上报令牌，两个配置相同则拒绝通道访问。"""
    admin, peer = settings.access_token, settings.channel_token
    if not supplied or not supplied.isascii() or admin == peer:
        return False
    choices = {"admin": (admin,), "peer": (peer,), "status": (admin, peer)}
    return any(key and key.isascii() and key.strip() and hmac.compare_digest(supplied, key)
               for key in choices.get(role, ()))


def check_bool(value: bool, field: str) -> bool:
    if type(value) is not bool:
        raise ChannelError(f"{field} 必须为布尔值")
    return value


def check_dispatch(allow_write: bool, wait: bool, timeout: int) -> None:
    check_bool(allow_write, "allow_write")
    check_bool(wait, "wait")
    if type(timeout) is not int or not 0 <= timeout <= 900:
        raise ChannelError("timeout 须为 0 到 900 的整数秒")
    if allow_write and not settings.channel_allow_write:
        raise ChannelError("未开启管理端写任务授权", 403)


def route(endpoint: dict) -> dict[str, str]:
    """只接受直接回环地址和显式端口，不允许路径、查询、用户信息或代理转发。"""
    if not isinstance(endpoint, dict):
        raise ChannelError("插件路由格式不正确")
    base, token = endpoint.get("base"), endpoint.get("token")
    if not isinstance(base, str) or not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,200}", token):
        raise ChannelError("插件路由或回调口令无效")
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\]):([1-9][0-9]{0,4})/?", base)
    if not match or int(match[2]) > 65535:
        raise ChannelError("插件路由必须是带端口的本机回环地址")
    host = "127.0.0.1" if match[1] == "localhost" else match[1]
    return {"base": f"http://{host}:{match[2]}", "token": token}


def fresh(now: int, reported_at) -> bool:
    try:
        reported = int(reported_at)
    except (TypeError, ValueError):
        return False
    return reported > 0 and 0 <= now - reported < settings.channel_heartbeat_ttl * 1000
