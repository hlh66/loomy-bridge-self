#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 Loomy 的模型同步进 WorkBuddy 的自定义模型清单（models.json）。

为什么需要反复执行而不是配一次就完事：
  models.json 里的 `apiKey` 必须是 Loomy 的 session token，而这个 token 会随客户端
  重新登录而变。写死的结果是——今天能用，某天用户重新登录 Loomy 后 WorkBuddy 里
  所有 Loomy 模型一起开始报鉴权失败，而报错看起来像"配置坏了"。

所以保持一致性的方式不是"记住要改"，而是让它可重复执行：任何时候跑一遍，清单
就与当前登录态和线上目录对齐。

用法：
    python sync_models.py            # 同步（会备份原文件）
    python sync_models.py --dry-run  # 只看会写什么，不动文件
    python sync_models.py --check    # 只报告是否已同步，不同步

退出码：0 已同步/无需同步；1 需要同步但用了 --check；2 出错。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sys
import time

# 登录态查找、网关探测、模型目录拉取都复用 loomy.py，避免两份实现漂移
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from loomy import LoomyError, chat_models, find_session, get_models, load_config, mask_account, resolve_base  # noqa: E402

MODELS_JSON = os.path.join(os.path.expanduser("~"), ".workbuddy", "models.json")
PROVIDER_TAG = "loomy"

# 目录里 max_output_tokens 标着 384000，那是模型理论极限，不是日常该用的值。
# WorkBuddy 会拿这个数字当每次请求的 max_tokens 上限发给网关，后果是：
#   - 网关照 38 万 token 规划生成，单请求动辄几十秒
#   - 超时断开后服务端仍在生成，占住账号的并发槽位
#   - 用户看到的就是界面一直转圈等响应
# 16384 输出的中文约一万字，覆盖绝大多数任务；真需要更长的活拆几轮更稳。
MAX_OUTPUT_CAP = 16384
# 输入侧同理。百万上下文本身是真的，但按满值发给网关同样会拖慢调度。
MAX_INPUT_CAP = 262144
# 名字格式：`Loomy · 模型名 · xN`
#
# 为什么要带 Loomy 前缀：设置页的「自定义模型」把所有自定义模型平铺在一起，标题写死为
# 「自定义模型」，不显示来源。用户同时装了别家模型时，不带前缀根本分不清。
#
# `· xN` 倍率也不能省：0.5 和 2.5 差五倍，选模型时这是最要紧的信息。
NAME_PREFIX = "Loomy"
NAME_SEP = " · "

# id 与 WorkBuddy 内置的「自动选择」冲突。WorkBuddy 日志里 "resolved ids: auto"
# 指的是它自己的自动路由模型，同名自定义条目会被它当成自家模型处理，
# 轻则不显示，重则整个 models.json 被回写成空数组（实测发生过）。跳过。
RESERVED_IDS = {"auto"}


def split_name_and_multiplier(raw: str) -> tuple[str, float | None]:
    """从 `DeepSeek V4.1 Flash(x2.0)` 拆出 (`DeepSeek V4.1 Flash`, 2.0)。

    线上目录把倍率写在名称末尾的括号里，有的用半角有的用全角括号。
    拆不出来就原样返回，倍率给 None。
    """
    text = raw.strip()
    for open_paren, close_paren in (("(", ")"), ("（", "）")):
        if not text.endswith(close_paren):
            continue
        start = text.rfind(open_paren)
        if start < 0:
            continue
        inside = text[start + 1 : -1].strip().lstrip("xX")
        try:
            return text[:start].strip(), float(inside)
        except ValueError:
            continue
    return text, None


def display_name(raw_name: str) -> str:
    """拼出 `Loomy · 模型名 · xN`。

    对已渲染的名字幂等——同步跑第二遍不会把名字越叠越长。
    识别三种输入形态，只解析一次：
      - 线上目录：`DeepSeek V4.1 Flash(x2.0)`
      - 已渲染过：`Loomy · DeepSeek V4.1 Flash · x2`
      - 不带前缀的渲染：`DeepSeek V4.1 Flash · x2`
    """
    text = raw_name.strip()

    # 先剥掉可能已存在的前缀，否则下面拆出的 base 会带着 "Loomy ·..."
    if text.startswith(NAME_PREFIX):
        text = text[len(NAME_PREFIX) :].lstrip(NAME_SEP).strip()

    base, multiplier = split_name_and_multiplier(text)

    if multiplier is None:
        # 已渲染形态的尾段是 `x2.0`，倍率在括号外，单独读一次
        head, _, tail = text.rpartition(NAME_SEP)
        if head and tail[:1] in ("x", "X"):
            try:
                multiplier = float(tail[1:])
                base = head.strip()
            except ValueError:
                pass

    parts = [NAME_PREFIX, base]
    if multiplier is not None:
        parts.append(f"x{multiplier:g}")
    return NAME_SEP.join(parts)


# WorkBuddy 的思考档位枚举是固定的：off / minimal / low / medium / high / xhigh / max
# （见 app.asar 里的 Np 数组）。Loomy 网关用的是另一套：none / low / medium / high / xhigh。
#
# 两边直接混用会出问题——把 "none" 写进 supportedEfforts，它不在平台枚举里，
# 思考强度选择器就渲染不出来，用户看不到也选不了档位。必须在边界上做翻译：
#   - supportedEfforts 必须是平台枚举
#   - thinkingLevelMap 负责把平台档位翻译回 Loomy 的 wire 值
# thinkingLevelMap 的语义：键是平台档位，值是发给网关的值，null 表示不支持该档。
# 只有定义了 thinkingLevelMap，平台才会放出 xhigh（内置的兜底规则会把 xhigh 压成 high）。
PLATFORM_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def build_reasoning(loomy_efforts: list[str], default_loomy: str | None) -> dict | None:
    """把 Loomy 的档位列表翻译成平台格式。

    返回 (reasoning, thinkingLevelMap) 中的 reasoning 部分；
    thinkingLevelMap 由 build_level_map 生成，二者必须配套使用。
    """
    wanted = {str(e).strip().lower() for e in loomy_efforts if str(e).strip()}
    level_map = build_level_map(wanted)
    if level_map is None:
        return None

    supported = [level for level in PLATFORM_LEVELS if level != "off" and level_map.get(level) is not None]
    if not supported:
        return None

    default_level = to_platform_level(default_loomy, wanted) if default_loomy else None
    if default_level not in supported:
        default_level = supported[0]

    return {
        "defaultEffort": default_level,
        "supportedEfforts": supported,
        "canDisableThinking": level_map.get("off") is not None,
    }


def to_platform_level(loomy_effort: str | None, wanted: set[str]) -> str | None:
    """Loomy wire 值 → 平台档位。none 对应 off，其余同名。"""
    if not loomy_effort:
        return None
    value = loomy_effort.strip().lower()
    if value == "none":
        return "off" if "none" in wanted else None
    return value if value in wanted else None


def build_level_map(wanted: set[str]) -> dict | None:
    """生成 thinkingLevelMap：平台档位 → Loomy wire 值。

    只声明 Loomy 真正支持的档位，不支持的填 null。
    平台靠这张表决定下拉里出现哪几个档位、以及发请求时该填什么值。
    """
    if not wanted:
        return None
    return {
        "off": "none" if "none" in wanted else None,
        "minimal": "minimal" if "minimal" in wanted else None,
        "low": "low" if "low" in wanted else None,
        "medium": "medium" if "medium" in wanted else None,
        "high": "high" if "high" in wanted else None,
        "xhigh": "xhigh" if "xhigh" in wanted else None,
        "max": "max" if "max" in wanted else None,
    }


def _as_int(value: object, default: int, cap: int | None = None) -> int:
    """网关给的可能是数字、数字字符串，或干脆没有。取不到就用默认值。

    cap 用来给离谱的目录值封顶。Loomy 目录里 max_output_tokens 标着 384000，
    照抄进 models.json 会让 WorkBuddy 每次都按 38 万 token 的上限发请求：
    网关那边按这个规划生成，单次请求动辄几十秒，还容易把并发槽位占满，
    表现就是「一直等待模型响应」。
    """
    try:
        number = int(float(str(value).strip()))
        number = number if number > 0 else default
    except (TypeError, ValueError):
        number = default
    return min(number, cap) if cap else number


def to_workbuddy_entry(row: dict, session: str, base: str) -> dict:
    """把一条 Loomy 目录行翻译成 WorkBuddy 的自定义模型条目。"""
    model_id = str(row.get("id") or "").strip()
    if not model_id:
        raise LoomyError(f"目录里有一条模型没有 id，无法同步：{json.dumps(row, ensure_ascii=False)[:200]}")

    capabilities = row.get("capabilities") or {}
    efforts = row.get("reasoning_efforts")
    supports_reasoning = bool(capabilities.get("reasoning", False))

    raw_name = str(row.get("name") or model_id).strip()

    entry = {
        "id": model_id,
        "name": display_name(raw_name),
        "vendor": "Loomy",
        "url": base + "/chat/completions",
        "apiKey": session,
        "maxInputTokens": _as_int(row.get("context_length"), 131072, MAX_INPUT_CAP),
        "maxOutputTokens": _as_int(row.get("max_output_tokens"), 8192, MAX_OUTPUT_CAP),
        "supportsReasoning": supports_reasoning,
        "supportsImages": bool(capabilities.get("vision", False)),
        "supportsToolCall": bool(capabilities.get("function_calling", True)),
        "temperature": 0.7,
        "tags": ["custom"],
        "disabled": False,
        "provider": PROVIDER_TAG,
    }

    if supports_reasoning and isinstance(efforts, list) and efforts:
        reasoning = build_reasoning(efforts, row.get("default_reasoning_effort"))
        if reasoning:
            entry["reasoning"] = reasoning
            entry["thinkingLevelMap"] = build_level_map(
                {str(e).strip().lower() for e in efforts if str(e).strip()}
            )
        else:
            # 目录声称支持思考但一个有效档位都没有（比如只给了 none）。
            # 这时报 supportsReasoning=True 会让界面显示一个空的档位选择器，
            # 不如老实标成非思考模型。
            entry["supportsReasoning"] = False

    return entry


def load_models_json(path: str) -> tuple[list[dict], bool]:
    """返回 (模型条目列表, 原文件是否为裸数组)。坏文件直接报错，不覆盖。

    用 utf-8-sig 读：Windows 上有些编辑器会给文件加 BOM，普通 utf-8 会直接解析失败，
    那会让用户看到「不是合法 JSON」却找不到任何语法问题。
    """
    if not os.path.isfile(path):
        return [], False
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except OSError as error:
        raise LoomyError(f"models.json 读不了：{path}\n{error}")
    except ValueError as error:
        raise LoomyError(f"{path} 不是合法 JSON（{error}）。先修好它再来，本脚本不会覆盖坏文件。")

    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)], True
    if isinstance(data, dict):
        return [row for row in (data.get("models") or []) if isinstance(row, dict)], False
    raise LoomyError(f"{path} 的结构不认识：既不是数组也不是对象。")


def merge(kept: list[dict], entries: list[dict]) -> list[dict]:
    """只替换本脚本管理的条目，用户自己配的其它模型原样保留。"""
    ours = {entry["id"] for entry in entries}
    survived = [row for row in kept if row.get("provider") != PROVIDER_TAG and row.get("id") not in ours]
    return survived + entries


def signature(rows: list[dict]) -> str:
    """只取本脚本管的条目，用来判断是否已同步。"""
    ours = [row for row in rows if row.get("provider") == PROVIDER_TAG]
    return json.dumps(sorted(ours, key=lambda row: str(row.get("id"))), sort_keys=True, ensure_ascii=False)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="把 Loomy 模型同步进 WorkBuddy 的 models.json")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要写入的内容")
    parser.add_argument("--check", action="store_true", help="只检查是否已同步")
    parser.add_argument("--path", default=MODELS_JSON, help=f"models.json 路径（默认 {MODELS_JSON}）")
    args = parser.parse_args(argv)

    try:
        config = load_config()
        session, session_path = find_session(config)
        token = session["session"]
        base = resolve_base(config, token, session_path, None)
        catalog = chat_models(get_models(token, base))
    except LoomyError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    entries = [
        to_workbuddy_entry(row, token, base)
        for row in catalog
        if str(row.get("id") or "") not in RESERVED_IDS
    ]
    kept, was_list = load_models_json(args.path)
    already = signature(kept) == signature(entries)

    if args.check:
        print(f"账号 {mask_account(session)}   网关 {base}   目录 {len(entries)} 个模型")
        print("状态：" + ("已同步" if already else "需要同步"))
        return 0 if already else 1

    merged = merge(kept, entries)
    payload = (
        merged
        if was_list
        else {"models": merged, "availableModels": [row["id"] for row in merged if row.get("id")]}
    )

    if args.dry_run:
        # 必须脱敏：payload 里每条都含 apiKey（就是 Loomy 的 session token），
        # 直接打印会让用户把 token 贴进对话或日志里。
        safe = copy.deepcopy(payload)
        rows = safe if isinstance(safe, list) else (safe.get("models") or [])
        for row in rows:
            if isinstance(row, dict) and row.get("apiKey"):
                row["apiKey"] = "<redacted>"
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        print(f"\n[dry-run] 未写入。目录 {len(entries)} 个模型，目标 {args.path}")
        return 0

    if already:
        print(f"已是最新（{len(entries)} 个模型），未改动 {args.path}")
        return 0

    try:
        os.makedirs(os.path.dirname(args.path) or ".", exist_ok=True)
    except OSError as error:
        raise LoomyError(f"建不了目录：{os.path.dirname(args.path)}\n{error}")

    if os.path.isfile(args.path):
        backup = f"{args.path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            shutil.copy2(args.path, backup)
            print(f"已备份原文件 → {backup}")
        except OSError as error:
            # 备份失败不阻断同步，但要告诉用户
            print(f"警告：备份失败（{error}），继续写入。", file=sys.stderr)

    # 先写临时文件再 os.replace 原子替换。直接 open("w") 一旦中途失败（磁盘满、
    # 文件被 WorkBuddy 占用），用户的 models.json 会被截断成半个文件。
    temp = f"{args.path}.tmp-{os.getpid()}"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temp, args.path)
    except OSError as error:
        try:
            os.path.isfile(temp) and os.unlink(temp)
        except OSError:
            pass
        raise LoomyError(
            f"写不进 {args.path}：{error}\n"
            "如果 WorkBuddy 正在运行并占用了这个文件，完全退出 WorkBuddy 后重试。"
        )

    print(f"已同步 {len(entries)} 个 Loomy 模型 → {args.path}")
    for entry in entries:
        print(f"  {entry['id']:<26} {entry['name']}")
    print("\n约 3 秒后自动生效；若模型下拉里没出现，完全退出 WorkBuddy 再启动。")
    return 0


if __name__ == "__main__":
    # 这个脚本也能被直接调用（loomy.cmd sync 是转交过来的），
    # 所以必须自己兜住异常，不能把 traceback 甩给用户。
    try:
        sys.exit(main(sys.argv[1:]))
    except LoomyError as error:
        print(f"错误：{error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        if os.environ.get("LOOMY_DEBUG"):
            raise
        print(f"错误：{type(error).__name__}: {error}", file=sys.stderr)
        print("（设 LOOMY_DEBUG=1 可查看完整堆栈）", file=sys.stderr)
        sys.exit(2)
