"""
文件名生成器模块

生成“名称_jm号”格式的输出文件名，并对标题做文件系统安全清洗。
"""

import re
import time

# Windows/通用文件系统文件名非法字符：\ / : * ? " < > | 及控制字符
_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
# Windows 保留名（CON/PRN/AUX/NUL/COM1..9/LPT1..9），单独作为文件名会失败
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
# 标题过长会导致完整路径超出文件系统限制，预留空间给 jm号/章节/扩展名
_MAX_TITLE_LEN = 100


def sanitize_title(title: str) -> str:
    """
    清洗本子标题，使其可安全用作文件名的一部分。

    - 替换非法字符为空格
    - 折叠连续空白、去除首尾空白与结尾的点（Windows 不允许）
    - 超长时截断
    - Windows 保留名加前缀规避
    - 空标题返回空字符串
    """
    if not title:
        return ""
    cleaned = _ILLEGAL_CHARS.sub(" ", str(title))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    if len(cleaned) > _MAX_TITLE_LEN:
        cleaned = cleaned[:_MAX_TITLE_LEN].rstrip(". ")
    if cleaned.upper() in _RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def generate_album_filename(
    album_id: str,
    password: str = "",
    chapter_idx: int | None = None,
    show_password: bool = False,
    title: str = "",
) -> str:
    """
    生成下载文件名：名称_jm号（章节下载再附 _ChN）。

    Args:
        album_id: 本子ID（jm号）
        password: 打包密码
        chapter_idx: 章节序号 (仅章节下载时传入)
        show_password: 是否显示密码提示
        title: 本子标题，清洗后作为文件名前缀；为空时退回纯 ID

    Returns:
        生成的文件名 (不含扩展名)
    """
    safe_title = sanitize_title(title)
    base = f"{safe_title}_{album_id}" if safe_title else str(album_id)

    if chapter_idx is not None:
        base = f"{base}_Ch{chapter_idx}"

    # 时间戳仅用于标题为空时区分重复下载，正常情况不需要
    if not safe_title:
        base = f"{base}_{int(time.time())}"

    # 可选：添加密码提示
    if show_password and password:
        base += f"#PW{password}"

    return base
