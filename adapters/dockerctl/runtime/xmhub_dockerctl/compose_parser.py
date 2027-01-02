"""Strict Compose YAML subset parser, .env file parser, and scoped variable interpolation."""

from __future__ import annotations

import json
import math
import re
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

COMPOSE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
COMPOSE_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:PASS|PASSWORD|PASSWD|SECRET|TOKEN|KEY|APIKEY|CREDENTIAL|AUTH|PRIVATE|CERT|COOKIE|DSN)(?:$|_)",
    re.IGNORECASE,
)
MAX_COMPOSE_ENV_ENTRIES = 256
MAX_COMPOSE_ENV_VALUE_LEN = 8192
COMPOSE_ACTION_ALLOWED = frozenset({"start", "stop", "restart"})


def _no_duplicate_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise SecurityBoundaryError(
                "DUPLICATE_COMPOSE_KEY",
                f"Compose 配置存在重复键: {k}",
                int(HTTPStatus.BAD_REQUEST),
            )
        out[k] = v
    return out


def _strip_yaml_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    if in_single or in_double:
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 字符串引号未闭合",
            int(HTTPStatus.BAD_REQUEST),
        )
    return line.rstrip()


def _split_yaml_mapping_kv(expr: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(expr):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(expr) or expr[idx + 1] == " ":
                key = expr[:idx].strip()
                val = expr[idx + 1 :].strip()
                if not key:
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 映射键名不能为空",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if key.startswith('"'):
                    if not key.endswith('"') or len(key) < 2:
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 双引号映射键语法无效",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    try:
                        parsed_key = json.loads(key)
                    except json.JSONDecodeError as exc:
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 双引号映射键转义无效",
                            int(HTTPStatus.BAD_REQUEST),
                        ) from exc
                    if not isinstance(parsed_key, str):
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 映射键必须为字符串",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    key = parsed_key
                elif key.startswith("'"):
                    if not key.endswith("'") or len(key) < 2:
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 单引号映射键语法无效",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    inner = key[1:-1]
                    chars: list[str] = []
                    pos = 0
                    while pos < len(inner):
                        qch = inner[pos]
                        if qch == "'":
                            if pos + 1 >= len(inner) or inner[pos + 1] != "'":
                                raise SecurityBoundaryError(
                                    "UNSUPPORTED_COMPOSE_SYNTAX",
                                    "Compose 单引号映射键引号转义无效",
                                    int(HTTPStatus.BAD_REQUEST),
                                )
                            chars.append("'")
                            pos += 2
                        else:
                            chars.append(qch)
                            pos += 1
                    key = "".join(chars)
                elif key.endswith(("'", '"')):
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 映射键引号未匹配",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if not key:
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 映射键名不能为空",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if key == "<<":
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "安全审计禁止使用 YAML 锚点合并语法 (<<)",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                return key, val
    return None


def _parse_yaml_scalar(raw_val: str) -> Any:
    if raw_val.startswith('"'):
        if not raw_val.endswith('"') or len(raw_val) < 2:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 双引号标量语法无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            return json.loads(raw_val)
        except json.JSONDecodeError as exc:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 双引号标量转义无效",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
    if raw_val.startswith("'"):
        if not raw_val.endswith("'") or len(raw_val) < 2:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 单引号标量语法无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        inner = raw_val[1:-1]
        chars: list[str] = []
        pos = 0
        while pos < len(inner):
            qch = inner[pos]
            if qch == "'":
                if pos + 1 >= len(inner) or inner[pos + 1] != "'":
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 单引号标量引号转义无效",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                chars.append("'")
                pos += 2
            else:
                chars.append(qch)
                pos += 1
        return "".join(chars)

    scalar_syntax_check = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]{0,127}(?::?-[^{}$]*)?\}", "", raw_val)
    if raw_val.startswith(("&", "*", "!", "|", ">")) or any(
        c in scalar_syntax_check for c in ("{", "}", "[", "]")
    ):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "安全审计禁止在 YAML 中混用流式集合、锚点别名、自定义标签或多行块标量；请使用标准缩进 YAML 或纯 JSON",
            int(HTTPStatus.BAD_REQUEST),
        )
    low = raw_val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?[0-9]+", raw_val):
        return int(raw_val)
    return raw_val


def _parse_strict_yaml_tokens(
    tokens: list[tuple[int, int, str]],
    idx: int,
    expected_min_indent: int,
    *,
    stop_on_same_indent_mapping: bool = False,
) -> tuple[Any, int]:
    if idx >= len(tokens):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 结构意外结束",
            int(HTTPStatus.BAD_REQUEST),
        )
    base_indent, _, first_text = tokens[idx]
    if base_indent < expected_min_indent:
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 缩进层级无效",
            int(HTTPStatus.BAD_REQUEST),
        )

    is_seq = first_text == "-" or first_text.startswith("- ")
    if is_seq:
        items: list[Any] = []
        while idx < len(tokens):
            ind, _, txt = tokens[idx]
            if ind < base_indent:
                break
            if ind == base_indent and not (txt == "-" or txt.startswith("- ")):
                if stop_on_same_indent_mapping:
                    break
                raise SecurityBoundaryError(
                    "UNSUPPORTED_COMPOSE_SYNTAX",
                    "Compose 列表缩进或项标记不一致",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if ind != base_indent:
                raise SecurityBoundaryError(
                    "UNSUPPORTED_COMPOSE_SYNTAX",
                    "Compose 列表缩进或项标记不一致",
                    int(HTTPStatus.BAD_REQUEST),
                )
            rest = txt[1:].strip()
            idx += 1
            if not rest:
                child_val, idx = _parse_strict_yaml_tokens(tokens, idx, base_indent + 1)
                items.append(child_val)
                continue
            inline_kv = _split_yaml_mapping_kv(rest)
            if inline_kv is not None:
                k0, v0_raw = inline_kv
                entry_map: dict[str, Any] = {}
                after_dash = txt[1:]
                k0_col = base_indent + 1 + (len(after_dash) - len(after_dash.lstrip(" ")))
                if v0_raw == "":
                    if idx >= len(tokens) or tokens[idx][0] <= base_indent:
                        v0_parsed = None
                    elif tokens[idx][0] == k0_col:
                        if tokens[idx][2] == "-" or tokens[idx][2].startswith("- "):
                            v0_parsed, idx = _parse_strict_yaml_tokens(
                                tokens, idx, k0_col, stop_on_same_indent_mapping=True
                            )
                        else:
                            v0_parsed = None
                    else:
                        v0_parsed, idx = _parse_strict_yaml_tokens(tokens, idx, k0_col)
                else:
                    v0_parsed = _parse_yaml_scalar(v0_raw)
                entry_map[k0] = v0_parsed
                if idx < len(tokens) and tokens[idx][0] > base_indent:
                    sibling_indent = tokens[idx][0]
                    while idx < len(tokens) and tokens[idx][0] >= sibling_indent:
                        s_ind, _, s_txt = tokens[idx]
                        if s_ind != sibling_indent:
                            raise SecurityBoundaryError(
                                "UNSUPPORTED_COMPOSE_SYNTAX",
                                "Compose 列表内嵌字典缩进不一致",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        skv = _split_yaml_mapping_kv(s_txt)
                        if skv is None:
                            raise SecurityBoundaryError(
                                "UNSUPPORTED_COMPOSE_SYNTAX",
                                "Compose 列表内嵌项不是有效键值映射",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        sk, sv_raw = skv
                        if sk in entry_map:
                            raise SecurityBoundaryError(
                                "DUPLICATE_COMPOSE_KEY",
                                f"Compose 配置存在重复键: {sk}",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        idx += 1
                        if sv_raw == "":
                            if idx >= len(tokens):
                                sv_val = None
                            elif tokens[idx][0] == sibling_indent and (
                                tokens[idx][2] == "-" or tokens[idx][2].startswith("- ")
                            ):
                                sv_val, idx = _parse_strict_yaml_tokens(
                                    tokens, idx, sibling_indent, stop_on_same_indent_mapping=True
                                )
                            elif tokens[idx][0] <= sibling_indent:
                                sv_val = None
                            else:
                                sv_val, idx = _parse_strict_yaml_tokens(tokens, idx, sibling_indent + 1)
                        else:
                            sv_val = _parse_yaml_scalar(sv_raw)
                        entry_map[sk] = sv_val
                items.append(entry_map)
            else:
                items.append(_parse_yaml_scalar(rest))
        return items, idx

    mapping: dict[str, Any] = {}
    while idx < len(tokens):
        ind, _, txt = tokens[idx]
        if ind < base_indent:
            break
        if ind != base_indent:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 字典缩进层级不一致",
                int(HTTPStatus.BAD_REQUEST),
            )
        if txt == "-" or txt.startswith("- "):
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 同一缩进层级不允许混用字典与列表",
                int(HTTPStatus.BAD_REQUEST),
            )
        kv = _split_yaml_mapping_kv(txt)
        if kv is None:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                f"无法解析的 Compose 映射行: {txt[:48]}",
                int(HTTPStatus.BAD_REQUEST),
            )
        key, val_raw = kv
        if key in mapping:
            raise SecurityBoundaryError(
                "DUPLICATE_COMPOSE_KEY",
                f"Compose 配置存在重复键: {key}",
                int(HTTPStatus.BAD_REQUEST),
            )
        idx += 1
        if val_raw == "":
            if idx >= len(tokens):
                mapping[key] = None
            elif tokens[idx][0] == base_indent and (
                tokens[idx][2] == "-" or tokens[idx][2].startswith("- ")
            ):
                child_val, idx = _parse_strict_yaml_tokens(
                    tokens, idx, base_indent, stop_on_same_indent_mapping=True
                )
                mapping[key] = child_val
            elif tokens[idx][0] <= base_indent:
                mapping[key] = None
            else:
                child_val, idx = _parse_strict_yaml_tokens(tokens, idx, base_indent + 1)
                mapping[key] = child_val
        else:
            mapping[key] = _parse_yaml_scalar(val_raw)
    return mapping, idx


def parse_compose_document(raw_text: str) -> dict[str, Any]:
    """Parse JSON or strict indented YAML into a pure Python dict AST; fail closed on ambiguous syntax."""
    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text) > 128 * 1024:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_YAML",
            "Compose 编排内容为空或超出 128 KiB 上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\x00" in raw_text:
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 内容包含非法空字节", int(HTTPStatus.BAD_REQUEST))

    trimmed = raw_text.strip()
    if trimmed.startswith("{"):
        try:
            doc = json.loads(trimmed, object_pairs_hook=_no_duplicate_json_pairs)
        except SecurityBoundaryError:
            raise
        except (ValueError, RecursionError) as exc:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "JSON 格式的 Compose 内容解析失败",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
        if not isinstance(doc, dict):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 顶层结构必须为映射对象", int(HTTPStatus.BAD_REQUEST))
        return doc

    tokens: list[tuple[int, int, str]] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        if "\t" in raw_line:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                f"第 {line_no} 行包含 Tab 缩进，请统一使用空格缩进",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned = _strip_yaml_inline_comment(raw_line)
        if not cleaned.strip():
            continue
        stripped = cleaned.lstrip(" ")
        if stripped in ("---", "..."):
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "安全审计不支持多文档 YAML 分隔符 (--- / ...)",
                int(HTTPStatus.BAD_REQUEST),
            )
        indent = len(cleaned) - len(stripped)
        tokens.append((indent, line_no, stripped))

    if not tokens:
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 内容不包含有效配置", int(HTTPStatus.BAD_REQUEST))
    try:
        parsed, next_idx = _parse_strict_yaml_tokens(tokens, 0, 0)
    except (ValueError, RecursionError) as exc:
        raise SecurityBoundaryError("UNSUPPORTED_COMPOSE_SYNTAX", "Compose 数值或嵌套结构无效", 400) from exc
    if next_idx != len(tokens) or not isinstance(parsed, dict):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 顶层必须为单一映射对象",
            int(HTTPStatus.BAD_REQUEST),
        )
    return parsed


def _parse_strict_yaml_bool(val: Any, *, field_name: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
    raise SecurityBoundaryError(
        "INVALID_COMPOSE_YAML",
        f"Compose 字段 {field_name} 必须为布尔值 (true / false)",
        int(HTTPStatus.BAD_REQUEST),
    )


def _unescape_compose_dollars(value: str) -> str:
    """Unescape Docker Compose literal `$$` sequences to match runtime Compose resolution."""
    return value.replace("$$", "$")


def is_compose_secret_key(key: str) -> bool:
    return bool(COMPOSE_SECRET_KEY_RE.search(key or ""))


def validate_compose_env_map(
    raw_env: Any,
    *,
    existing_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Validate stack-scoped .env entries supplied via dict or [{key, value, keepExisting?}] list."""
    if raw_env is None:
        return dict(existing_env or {})
    clean: dict[str, str] = {}
    if isinstance(raw_env, dict):
        items: list[tuple[Any, Any, bool]] = [(k, v, False) for k, v in raw_env.items()]
    elif isinstance(raw_env, list):
        items = []
        for idx, row in enumerate(raw_env):
            if not isinstance(row, dict):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_ENV",
                    f"环境变量列表第 {idx + 1} 项必须为对象",
                    int(HTTPStatus.BAD_REQUEST),
                )
            items.append((row.get("key"), row.get("value"), bool(row.get("keepExisting"))))
    else:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_ENV",
            "env 字段必须为键值对象或变量项列表",
            int(HTTPStatus.BAD_REQUEST),
        )

    if len(items) > MAX_COMPOSE_ENV_ENTRIES:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_ENV",
            f"单个编排栈最多支持 {MAX_COMPOSE_ENV_ENTRIES} 个 .env 环境变量",
            int(HTTPStatus.BAD_REQUEST),
        )

    prior = existing_env or {}
    for raw_key, raw_val, keep_existing in items:
        if not isinstance(raw_key, str) or not COMPOSE_ENV_KEY_RE.fullmatch(raw_key.strip()):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ENV",
                f"非法环境变量名称: {raw_key!r}（仅允许字母/下划线开头及字母/数字/下划线）",
                int(HTTPStatus.BAD_REQUEST),
            )
        key = raw_key.strip()
        if keep_existing and key in prior:
            val_str = prior[key]
        else:
            if raw_val is None:
                val_str = ""
            elif isinstance(raw_val, bool):
                val_str = "true" if raw_val else "false"
            elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                if isinstance(raw_val, float) and not math.isfinite(raw_val):
                    raise SecurityBoundaryError(
                        "INVALID_COMPOSE_ENV",
                        f"环境变量 {key} 的值必须为有限标量",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                val_str = str(raw_val)
            elif isinstance(raw_val, str):
                val_str = raw_val
            else:
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_ENV",
                    f"环境变量 {key} 的值必须为字符串或标量",
                    int(HTTPStatus.BAD_REQUEST),
                )
        if "\x00" in val_str or "\r" in val_str or "\n" in val_str:
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ENV",
                f"环境变量 {key} 不允许包含换行符或空字节",
                int(HTTPStatus.BAD_REQUEST),
            )
        if len(val_str) > MAX_COMPOSE_ENV_VALUE_LEN:
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ENV",
                f"环境变量 {key} 的长度超出上限（{MAX_COMPOSE_ENV_VALUE_LEN} 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        clean[key] = val_str
    return clean


def serialize_compose_env(env_map: dict[str, str]) -> bytes:
    """Serialize stack-scoped .env map to deterministic private KEY=VALUE lines."""
    lines: list[str] = []
    for key in sorted(env_map.keys()):
        val = env_map[key]
        if (
            val == ""
            or val != val.strip()
            or any(ch in val for ch in ('"', "'", "\\", "#", " ", "\t", "$"))
        ):
            encoded = json.dumps(val, ensure_ascii=False)
        else:
            encoded = val
        lines.append(f"{key}={encoded}")
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def parse_compose_env_text(raw_text: str) -> dict[str, str]:
    """Parse stack-scoped private .env text strictly without consulting host environment."""
    result: dict[str, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        raw_key, raw_val = stripped.split("=", 1)
        key = raw_key.strip()
        if not COMPOSE_ENV_KEY_RE.fullmatch(key):
            continue
        val_part = raw_val.strip()
        if len(val_part) >= 2 and val_part[0] == '"' and val_part[-1] == '"':
            try:
                parsed = json.loads(val_part)
                if isinstance(parsed, str):
                    val_part = parsed
            except ValueError:
                val_part = val_part[1:-1]
        elif len(val_part) >= 2 and val_part[0] == "'" and val_part[-1] == "'":
            val_part = val_part[1:-1]
        if "\x00" in val_part or "\r" in val_part or "\n" in val_part:
            continue
        result[key] = val_part
    return result


def read_compose_env_file(env_path: Path) -> dict[str, str]:
    if env_path.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈 .env 文件禁止为符号链接")
    if not env_path.is_file():
        return {}
    try:
        raw = env_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return parse_compose_env_text(raw)


def format_compose_env_entries(env_map: dict[str, str], *, reveal: bool = False) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for key in sorted(env_map.keys()):
        val = env_map[key]
        secret = is_compose_secret_key(key)
        masked = bool(secret and not reveal)
        entries.append(
            {
                "key": key,
                "value": "" if masked else val,
                "secret": secret,
                "masked": masked,
            }
        )
    return entries


def _resolve_compose_string_vars(text: str, env_vars: dict[str, str], path: str) -> str:
    """Resolve ${VAR}, ${VAR:-default}, ${VAR-default}, and $$ strictly from stack env_vars."""
    if "$" not in text:
        return text
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch != "$":
            out.append(ch)
            idx += 1
            continue
        if idx + 1 >= length:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含未转义的 $ 符号；如需字面量 $ 请使用 $$ 转义",
                int(HTTPStatus.BAD_REQUEST),
            )
        nxt = text[idx + 1]
        if nxt == "$":
            out.append("$")
            idx += 2
            continue
        if nxt != "{":
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 仅支持 ${{VAR}} 或 ${{VAR:-default}} 形式引用栈内 .env 变量，禁止裸 $VAR 语法",
                int(HTTPStatus.BAD_REQUEST),
            )
        close_idx = text.find("}", idx + 2)
        if close_idx == -1:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含未闭合的变量插值表达式",
                int(HTTPStatus.BAD_REQUEST),
            )
        expr = text[idx + 2 : close_idx]
        if not expr:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含空的变量插值表达式 ${{}}",
                int(HTTPStatus.BAD_REQUEST),
            )
        if ":-" in expr:
            var_name, default_val = expr.split(":-", 1)
            mode = "default_if_empty"
        elif "-" in expr and not any(op in expr.split("-", 1)[0] for op in (":", "?", "+")):
            var_name, default_val = expr.split("-", 1)
            mode = "default_if_unset"
        else:
            var_name, default_val = expr, None
            mode = "required"

        if not COMPOSE_ENV_KEY_RE.fullmatch(var_name):
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含不支持或非法的变量插值语法 ${{{expr}}}",
                int(HTTPStatus.BAD_REQUEST),
            )
        if default_val is not None and "$" in default_val:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 的默认值中禁止嵌套变量插值",
                int(HTTPStatus.BAD_REQUEST),
            )

        if mode == "required":
            if var_name not in env_vars:
                raise SecurityBoundaryError(
                    "COMPOSE_INTERPOLATION_DENIED",
                    f"编排字段 ({path}) 引用了未定义的变量 ${{{var_name}}}，请在当前编排栈的 .env 变量中配置（禁止读取宿主机环境变量）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            resolved = env_vars[var_name]
        elif mode == "default_if_empty":
            val = env_vars.get(var_name)
            resolved = val if (val is not None and val != "") else (default_val or "")
        else:
            resolved = env_vars[var_name] if var_name in env_vars else (default_val or "")

        out.append(resolved)
        idx = close_idx + 1
    return "".join(out)


def _resolve_compose_env_interpolation(
    node: Any,
    env_vars: dict[str, str],
    path: str = "$",
    depth: int = 0,
) -> Any:
    """Recursively resolve ${VAR} and ${VAR:-default} strictly against stack env_vars before auditing."""
    if depth > 64 or (isinstance(node, float) and not math.isfinite(node)):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 超出嵌套上限或含有非有限数值", 400)
    if isinstance(node, str):
        return _resolve_compose_string_vars(node, env_vars, path)
    if isinstance(node, list):
        return [
            _resolve_compose_env_interpolation(item, env_vars, f"{path}[{idx}]", depth + 1)
            for idx, item in enumerate(node)
        ]
    if isinstance(node, dict):
        resolved_dict: dict[Any, Any] = {}
        for key, val in node.items():
            key_str = str(key)
            resolved_key = _resolve_compose_string_vars(key_str, env_vars, f"{path}.<key>")
            resolved_dict[resolved_key] = _resolve_compose_env_interpolation(
                val, env_vars, f"{path}.{resolved_key}", depth + 1
            )
        return resolved_dict
    return node


def _escape_compose_dollars(node: Any) -> Any:
    """Escape literal '$' as '$$' in canonical compose.yaml so Docker Compose CLI never reads host env."""
    if isinstance(node, str):
        return node.replace("$", "$$") if "$" in node else node
    if isinstance(node, list):
        return [_escape_compose_dollars(item) for item in node]
    if isinstance(node, dict):
        return {
            (k.replace("$", "$$") if isinstance(k, str) and "$" in k else k): _escape_compose_dollars(v)
            for k, v in node.items()
        }
    return node


def _reject_compose_interpolation(node: Any, path: str = "$", depth: int = 0) -> None:
    """Reject unescaped Docker Compose `$VAR` / `${...}` interpolation while allowing `$$` literal escapes."""
    if depth > 64 or (isinstance(node, float) and not math.isfinite(node)):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 超出嵌套上限或含有非有限数值", 400)
    if isinstance(node, str):
        if "$" in node.replace("$$", ""):
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"安全基线禁止在 Compose 编排字段 ({path}) 中使用环境变量插值 ($VAR / ${{...}})；如需字面量 $ 请使用 $$ 转义",
            )
        return
    if isinstance(node, list):
        for idx, item in enumerate(node):
            _reject_compose_interpolation(item, f"{path}[{idx}]", depth + 1)
        return
    if isinstance(node, dict):
        for key, val in node.items():
            key_str = str(key)
            _reject_compose_interpolation(key_str, f"{path}.<key>")
            _reject_compose_interpolation(val, f"{path}.{key_str}", depth + 1)
