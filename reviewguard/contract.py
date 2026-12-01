"""校验评价审查台的来件格式与稳定摘要。"""
import hashlib
import json
import re
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


class Rejected(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, code, message):
    if not condition:
        raise Rejected(code, message)


def fields(data, required, optional=()):
    require(isinstance(data, dict), "format", "来件应为对象")
    require(set(required) <= data.keys() <= set(required) | set(optional),
            "format", "来件字段不完整或含未知字段")
    return data


def key(value, label):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value),
            "format", f"{label}应为小写标识符")
    return value


def text(value, label, limit=1000):
    require(isinstance(value, str) and value.strip() and len(value) <= limit,
            "format", f"{label}为空或过长")
    require(not any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF
                    for char in value if char not in "\t\n"),
            "format", f"{label}含无效字符")
    return value


def number(value, label, lower=0, upper=2**53 - 1):
    require(type(value) is int and lower <= value <= upper, "format", f"{label}超出有效整数范围")
    return value


def choice(value, allowed, label):
    require(isinstance(value, str) and value in allowed, "format", f"{label}无效")
    return value


def sha(value, label):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value),
            "format", f"{label}应为 SHA-256 摘要")
    return value


def array(value, label, minimum=0, maximum=500):
    require(isinstance(value, list) and minimum <= len(value) <= maximum,
            "format", f"{label}长度超出限制")
    return value


def keys(value, label, minimum=0, maximum=500):
    result = [key(item, label) for item in array(value, label, minimum, maximum)]
    require(len(result) == len(set(result)), "duplicate", f"{label}内有重复编号")
    return sorted(result)


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def fingerprint(data):
    return hashlib.sha256(encode(data).encode("utf-8")).hexdigest()


def _object(pairs):
    data = {}
    for name, value in pairs:
        require(name not in data, "duplicate", "JSON 含重复字段")
        data[name] = value
    return data


def _constant(_):
    raise Rejected("format", "JSON 数值无效")


def read(path):
    with Path(path).open("rb") as stream:
        data = stream.read(4_194_305)
    require(len(data) <= 4_194_304, "limit", "JSON 来件过大")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except Rejected:
        raise
    except (ValueError, RecursionError) as exc:
        raise Rejected("format", "来件应为 UTF-8 JSON") from exc


def score(total, weight):
    if not weight:
        return None
    return str((Decimal(total) / Decimal(weight)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
