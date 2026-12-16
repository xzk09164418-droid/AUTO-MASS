"""通用脚本配置与清理执行共用的路径和进程名规则。"""

import ntpath
import os
import re
from functools import lru_cache
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit


def pasted_path(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    if text.lower().startswith("file:"):
        try:
            url = urlsplit(text)
        except ValueError:
            return text
        if url.path and not url.query and not url.fragment:
            path = unquote(url.path)
            if url.netloc and url.netloc.lower() != "localhost":
                path = "//" + url.netloc + path
            elif re.match(r"^/[a-zA-Z]:/", path):
                path = path[1:]
            if os.name == "nt" or ntpath.splitdrive(path)[0]:
                return ntpath.normpath(path)
            return os.path.normpath(path)
    return text


@lru_cache(maxsize=256)
def process_name_pattern(name: str, mode: str) -> re.Pattern[str]:
    if mode == "Wildcard":
        if any(c in name for c in '\\/:<>"|'):
            raise ValueError("进程名称只能填写文件名")
        pattern = re.escape(name).replace(r"\*", ".*").replace(r"\?", ".")
    elif mode == "Regex":
        pattern = name
    else:
        raise ValueError("未知的进程名称匹配方式")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"进程名称正则无效：{exc}") from exc


def validate_cleanup_target(name: str, path: str, mode: str, directory: bool) -> None:
    if not name:
        raise ValueError("请填写进程名称或匹配表达式")
    pattern = process_name_pattern(name, mode)
    if not path:
        # 无路径规则的作用域可能包含所有会话，拒绝会覆盖系统关键进程的规则。
        if any(pattern.fullmatch(exe) for exe in ("csrss.exe", "wininit.exe", "lsass.exe")):
            raise ValueError("无路径规则范围过大，请缩小名称范围或指定目录")
        return
    target = PureWindowsPath(path)
    if not target.is_absolute() or any(c in path for c in '*?"\r\n\0'):
        raise ValueError("清理路径必须是绝对文件或目录路径，路径不支持通配符")
    if not directory and not pattern.fullmatch(target.name):
        raise ValueError("进程名称与所选文件不匹配；要匹配子目录，请选择目录")
