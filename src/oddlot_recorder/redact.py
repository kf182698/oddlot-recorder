"""敏感資訊遮蔽：金鑰、密碼等已知字串，加上身分證字號與 IP 的格式比對（雙重保險）。

Shioaji 的連線事件 info 欄位含「身分證字號」與「對外 IP」（P0 實測），
本程式一律不保存 info；這裡的格式比對是防止其他路徑意外帶出。
"""

from __future__ import annotations

import re

# 台灣身分證／居留證：1 個英文字母 + 9 碼數字（第 2 碼 1、2 或 8、9）
_PERSON_ID = re.compile(r"(?<![A-Za-z0-9])[A-Z][1289]\d{8}(?![0-9])")
_IPV4 = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")


def scrub_patterns(text: str) -> str:
    text = _PERSON_ID.sub("＊身分證＊", text)
    return _IPV4.sub("＊IP＊", text)


class Redactor:
    """把已知敏感字串與身分證／IP 格式從輸出中遮掉（例外訊息也要過這一關）。"""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, *values: str | None) -> None:
        for v in values:
            if v and len(v) >= 4:
                self._secrets.add(v)

    def __call__(self, text: str) -> str:
        for s in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(s, "＊＊＊")
        return scrub_patterns(text)
