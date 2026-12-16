"""共享本机接口准入校验：仅允许本机回环调用，阻止非本机网页跨域访问。"""

import ipaddress
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def require_local(request: Request) -> None:
    """不信任转发头；放行不带 Origin 的本机原生客户端，阻止远程网页借助本机浏览器提交操作。"""
    try:
        if (
            not request.client
            or not ipaddress.ip_address(request.client.host).is_loopback
        ):
            raise ValueError
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in _LOOPBACK_HOSTS:
            raise ValueError
    except ValueError:
        raise HTTPException(
            status_code=403, detail="本地控制接口仅接受本机合法调用"
        ) from None
