"""DRF 安全解析器。"""

import re

from django.conf import settings
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.utils import json

MAX_JSON_DEPTH = 64
# 展开循环写法避免嵌套量词回溯（ReDoS）：整段跳过合法 JSON 字符串，仅统计结构括号。
JSON_TOKEN_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[\[\]{}]')


def validate_json_depth(text: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """在交给标准库 json 解析前限制嵌套层数，防止超深结构触发 RecursionError（500）。"""
    depth = 0
    for match in JSON_TOKEN_RE.finditer(text):
        token = match.group(0)
        if token in ("[", "{"):
            depth += 1
            if depth > max_depth:
                raise ParseError("JSON parse error - maximum nesting depth exceeded")
        elif token in ("]", "}"):
            depth -= 1


class SafeJSONParser(JSONParser):
    """限制 JSON 嵌套深度并兜底捕获 RecursionError，统一按 400 ParseError 拒绝。

    DRF 默认 JSONParser 仅捕获 ValueError；Python 的 json.load 在解析超深嵌套的
    数组/对象时抛出 RecursionError（继承自 RuntimeError），会直接穿透成 HTTP 500。
    """

    max_depth = MAX_JSON_DEPTH

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        encoding = parser_context.get("encoding", settings.DEFAULT_CHARSET)

        try:
            raw = stream.read()
            text = (
                raw.decode(encoding)
                if isinstance(raw, (bytes, bytearray))
                else str(raw)
            )
            validate_json_depth(text, self.max_depth)
            parse_constant = json.strict_constant if self.strict else None
            return json.loads(text, parse_constant=parse_constant)
        except (ValueError, RecursionError) as exc:
            raise ParseError(f"JSON parse error - {exc}") from exc
