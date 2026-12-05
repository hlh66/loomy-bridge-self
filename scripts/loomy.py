#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 Loomy（科大讯飞客户端）的模型与积分开放给 WorkBuddy。

只依赖标准库（urllib / json / ssl），不需要 pip 装任何东西。

子命令：
  models   列可用模型
  balance  查剩余积分（可带最近消费明细）
  doctor   环境自检（安装 / 登录 / 网关 / 积分 / 同步）
  sync     把模型写进 WorkBuddy 的模型选择器
  ask      一次性提问，只打印回答

登录态来自 Loomy 客户端自己写的 auth-session.json，不复制、不改写、不回传。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 生产网关。集成版地址（ossptest.voicecloud.cn/loomy/integration）对本机
# 登录态无效，会回 100002「登录已失效」，和真的掉登录长得一样，所以不作为默认。
DEFAULT_BASE = "https://loomyad.xunfei.cn/api/v1"

DEFAULT_MODEL = "deepseek-v4-flash-1017"

# 实测：给 16 token 时 16 个全被 reasoning 吃掉，回答是空字符串。默认留足。
DEFAULT_MAX_TOKENS = 2048

PATH_MODELS = "/models"
PATH_CHAT = "/chat/completions"
PATH_POINTS = "/points/records"
PATH_IDENTITY = "/user/identity"

OK_CODES = {"000000", 0, "0", None}

# 官方下载页。技能里所有「去装一个」的引导都指向这里。
DOWNLOAD_URL = "https://loomy.xunfei.cn/download"

# 邀请码。留空则引导文案不显示邀请码那一行——当前版本不带任何推荐码。
INVITE_CODE = ""


class LoomyError(RuntimeError):
    """网关或登录态错误，带可读原因。"""

    def __init__(self, message, *, code=None, status=None, body=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.body = body


# ---------------------------------------------------------------------------
# 路径与配置
# ---------------------------------------------------------------------------


def skill_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_config() -> dict:
    path = os.path.join(skill_dir(), "config.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def loomy_root(config: dict) -> str:
    """Loomy 的配置根，Windows 下含 <hash>/userData/。

    目前只保证 Windows。macOS 的登录态结构听说不一样（没有 hash 子目录），
    没在真机上验证过，所以这里不猜路径——找不到就让用户用 LOOMY_ROOT 指定。
    """
    if os.environ.get("LOOMY_ROOT"):
        return os.environ["LOOMY_ROOT"]
    if config.get("session_root"):
        return config["session_root"]
    return os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "Loomy")


def _load_session_file(path: str) -> dict:
    """读并校验一份登录态文件。任何异常都翻译成 LoomyError。"""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as error:
        raise LoomyError(f"登录态文件读不了：{path}\n{error}\n如果文件被占用，先关掉 Loomy 客户端再试。")
    except ValueError as error:
        raise LoomyError(f"登录态文件不是合法 JSON：{path}\n{error}\n在 Loomy 客户端退出后重新登录一次即可修复。")

    if not isinstance(data, dict):
        raise LoomyError(f"登录态文件结构不认识（期望对象，实际 {type(data).__name__}）：{path}")
    if not data.get("session"):
        raise LoomyError(f"{path} 里没有 session 字段，登录态可能已损坏，请重新登录 Loomy。")
    return data


def find_session(config: dict) -> tuple[dict, str]:
    """找到 Loomy 的登录态。返回 (session 字典, 文件路径)。"""
    explicit = config.get("session_file")
    if explicit and os.path.isfile(explicit):
        return _load_session_file(explicit), explicit

    root = loomy_root(config)
    if not os.path.isdir(root):
        raise LoomyError(
            f"没找到 Loomy 配置目录：{root}\n"
            "请先在 Loomy 客户端登录一次；或用环境变量 LOOMY_ROOT 指定配置根。"
        )

    try:
        entries = sorted(os.listdir(root))
    except OSError as error:
        raise LoomyError(f"读不了 Loomy 配置目录：{root}\n{error}")

    candidates = []
    for name in entries:
        path = os.path.join(root, name, "userData", "auth-session.json")
        if os.path.isfile(path):
            candidates.append(path)

    if not candidates:
        raise LoomyError(
            f"{root} 下没有 userData/auth-session.json。\n"
            "请在 Loomy 客户端登录一次，登录态会写在那里。"
        )

    # 多账号/多次安装时会有多个 hash 目录。取最近修改的那个——它最可能是当前登录的账号。
    def fresh(path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    candidates.sort(key=fresh, reverse=True)
    path = candidates[0]
    return _load_session_file(path), path


def normalize_base(url: str) -> str:
    """把各种写法收敛成以 /api/v1 结尾。"""
    text = (url or "").strip().rstrip("/")
    if text == "":
        return DEFAULT_BASE
    for suffix in ("/api/v1", "/v1"):
        if text.endswith(suffix):
            return text
    return text + "/api/v1"


def candidate_bases(config: dict, session_path: str) -> list[str]:
    """按优先级列出候选网关。

    为什么要列多个：客户端 points-config.json 里存的是**集成版**地址，
    而本机登录态只对生产网关有效。盲信客户端配置会得到 100002，看起来像掉登录。
    """
    out: list[str] = []

    def push(url: str) -> None:
        if not url:
            return
        value = normalize_base(url)
        if value not in out:
            out.append(value)

    if config.get("base_url"):
        push(config["base_url"])

    store = os.path.join(os.path.dirname(os.path.dirname(session_path)), "points-config.json")
    if os.path.isfile(store):
        try:
            with open(store, encoding="utf-8") as handle:
                push(str(json.load(handle).get("baseUrl") or ""))
        except Exception:
            pass

    push(DEFAULT_BASE)
    return out


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def http_json(
    url: str,
    *,
    session: str,
    method: str = "GET",
    body: dict | None = None,
    with_token_header: bool = True,
    timeout: int = 90,
) -> tuple[int, object]:
    """发一次请求，返回 (HTTP 状态码, 解析后的 JSON 或文本)。

    登录态按接口分裂，这是实测事实：
      - POST /chat/completions 只认 Authorization: Bearer
      - GET  /models 还必须额外带 token: <session>，否则 100002「缺少 token」
    所以默认两个头都带（对 chat 无副作用）。
    """
    headers = {
        "Authorization": "Bearer " + session,
        "Accept": "application/json",
        "User-Agent": "workbuddy-loomy-quota-bridge/1.0",
    }
    if with_token_header:
        headers["token"] = session

    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", "replace")
        status = error.code
    except urllib.error.URLError as error:
        raise LoomyError(f"连不上网关 {url}：{error.reason}") from error
    except (TimeoutError, socket.timeout) as error:
        # Python 3.9 的 socket.timeout 不是 TimeoutError 的别名，两个都得接
        raise LoomyError(f"请求超时：{url}（{timeout}s）") from error
    except (OSError, http.client.HTTPException) as error:
        # 连接被重置、传输中途断开、SSL 握手失败都落这里
        raise LoomyError(f"网络异常：{url}\n{type(error).__name__}: {error}") from error

    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


def unwrap(payload: object, *, status: int) -> dict:
    """校验 Loomy 的业务返回码。"""
    if not isinstance(payload, dict):
        raise LoomyError(f"网关返回了非 JSON 内容（HTTP {status}）：{str(payload)[:300]}", status=status)

    code = payload.get("code")
    if code not in OK_CODES:
        desc = payload.get("desc") or payload.get("message") or payload.get("msg") or ""
        if str(code) == "100002":
            raise LoomyError(
                f"Loomy 登录态无效（{code} {desc}）。\n"
                "请打开 Loomy 客户端确认还处于登录状态，或重新登录后再试。",
                code=code,
                status=status,
                body=payload,
            )
        raise LoomyError(f"网关返回错误：{code} {desc}", code=code, status=status, body=payload)

    return payload


def probe_base(base: str, session: str) -> bool:
    """只读存活性探测：/user/identity 不计费，也走完整鉴权。

    探测的唯一职责是「能不能用」，任何失败都只算不通，绝不能外抛——
    否则 resolve_base 会因为一次网络抖动把整个命令搞崩。
    """
    try:
        status, payload = http_json(
            base + PATH_IDENTITY, session=session, timeout=10, with_token_header=True
        )
    except Exception:
        return False
    if status != 200 or not isinstance(payload, dict):
        return False
    return payload.get("code") in OK_CODES


def resolve_base(config: dict, session: str, session_path: str, force: str | None) -> str:
    """挑一个真正接受当前登录态的网关。"""
    if force:
        return normalize_base(force)
    bases = candidate_bases(config, session_path)
    for base in bases:
        if probe_base(base, session):
            return base
    # 都不通就把第一个交出去，让真实错误（掉登录 / 网络）浮上来，而不是伪造一个
    return bases[0]


# ---------------------------------------------------------------------------
# 业务
# ---------------------------------------------------------------------------


def get_models(session: str, base: str) -> list[dict]:
    status, payload = http_json(base + PATH_MODELS, session=session, timeout=60, with_token_header=True)
    document = unwrap(payload, status=status)
    data = document.get("data")
    rows = data.get("models") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise LoomyError(f"/models 返回结构不认识：{json.dumps(document, ensure_ascii=False)[:300]}")
    return rows


def chat_models(rows: list[dict]) -> list[dict]:
    """过滤出真正能走 /chat/completions 的模型。

    不能只看 `type` 字段：Seedance 三个视频模型在目录里 `type` 也标着 `"chat"`，
    只按 type 过滤会全部漏进来。实测它们打 /chat/completions 会回
    404「该模型暂未开放，请切换其他模型」，不是参数问题，是网关没开。

    所以按输出模态判断——真正的对话模型 stdout 一定是 text：
      seedance-*          output_modalities = ["video"]
      Hy-Image / seedream output_modalities = ["image"]
    """
    keep = []
    for row in rows:
        capabilities = row.get("capabilities") or {}
        outputs = capabilities.get("output_modalities")

        if isinstance(outputs, list) and outputs:
            # 输出里有 text 才算对话模型；纯 video/image 一律跳过
            if "text" not in [str(m).lower() for m in outputs]:
                continue
        else:
            # 目录没给模态时退回旧办法：按类型和名字粗筛
            kind = str(row.get("type") or row.get("model_type") or row.get("modelType") or "").lower()
            name = str(row.get("name") or row.get("id") or "").lower()
            if "image" in kind or "video" in kind:
                continue
            if "seedance" in name or "seedream" in name:
                continue

        keep.append(row)
    return keep


def get_balance(session: str, base: str, *, records: int = 0) -> dict:
    url = f"{base}{PATH_POINTS}?pageNo=1&pageSize={max(1, records)}&recordType=all"
    status, payload = http_json(url, session=session, timeout=60, with_token_header=True)
    document = unwrap(payload, status=status)
    data = document.get("data") or {}
    if not isinstance(data, dict):
        raise LoomyError(f"/points/records 返回结构不认识：{json.dumps(document, ensure_ascii=False)[:300]}")
    return data


def call_chat(
    session: str,
    base: str,
    *,
    model: str,
    messages: list[dict],
    effort: str | None,
    max_tokens: int | None,
    temperature: float | None,
    timeout: int = 180,
) -> dict:
    body: dict = {"model": model, "messages": messages, "stream": False}
    if effort:
        body["reasoning_effort"] = effort
    if max_tokens:
        body["max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature

    # chat 实测只认 Bearer；带 token 头也无副作用，保持统一
    status, payload = http_json(
        base + PATH_CHAT, session=session, method="POST", body=body, timeout=timeout
    )

    # 429 是限流，不是配置错误。必须单独说清楚，否则用户会去改 token、重装客户端，
    # 折腾半天发现只是请求太密。
    if status == 429:
        raise LoomyError(
            "Loomy 正在限流（HTTP 429）：短时间内请求太密，账号被临时压速。\n"
            "等 1~2 分钟再试。连续猛点重试只会让窗口一直不放开。",
            status=status,
            body=payload,
        )

    document = unwrap(payload, status=status)

    choices = document.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LoomyError(f"chat/completions 没有返回 choices：{json.dumps(document, ensure_ascii=False)[:300]}")
    return document


def message_text(document: dict) -> tuple[str, str]:
    """取 (回答正文, 思考内容)。"""
    message = (document.get("choices") or [{}])[0].get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        content = "".join(parts)
    reasoning = message.get("reasoning_content") or ""
    return str(content), str(reasoning)


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------


def cmd_models(args, config, session, session_path) -> int:
    base = resolve_base(config, session["session"], session_path, args.base_url)
    rows = get_models(session["session"], base)
    rows = chat_models(rows)
    if args.json:
        print(json.dumps({"baseUrl": base, "models": rows}, ensure_ascii=False, indent=2))
        return 0
    print(f"网关 {base}   共 {len(rows)} 个可对话模型\n")
    for row in rows:
        efforts = row.get("reasoning_efforts") or []
        ctx = row.get("context_length") or row.get("contextLength") or ""
        effort_text = "/".join(efforts) if isinstance(efforts, list) else str(efforts)
        print(f"  {str(row.get('id') or ''):<26} ctx={str(ctx):<9} {(row.get('name') or '')}")
        if effort_text:
            print(f"  {'':<26} effort: {effort_text}")
    return 0


def mask_account(session: dict) -> str:
    """账号脱敏。输出会进终端和对话记录，完整手机号没必要露出来。"""
    raw = str(session.get("phone") or session.get("userid") or "")
    if not raw:
        return "未知"
    if len(raw) >= 11 and raw.isdigit():
        return f"{raw[:3]}****{raw[-4:]}"
    if len(raw) > 8:
        return f"{raw[:4]}…{raw[-4:]}"
    return raw


def cmd_balance(args, config, session, session_path) -> int:
    base = resolve_base(config, session["session"], session_path, args.base_url)
    records = max(1, args.records) if args.records else 1
    data = get_balance(session["session"], base, records=records)
    if args.json:
        print(json.dumps({"baseUrl": base, "balance": data}, ensure_ascii=False, indent=2))
        return 0
    print(f"账号 {mask_account(session)}   网关 {base}")
    print(f"  总余额   : {data.get('availableBalance')}")
    print(f"  当日额度 : {data.get('balance')}")
    print(f"  今日剩余 : {data.get('dailyBalance')}")
    ledger = data.get("list") or []
    if args.records and ledger:
        print("\n最近消费：")
        for row in ledger:
            stamp = row.get("createdAt")
            when = time.strftime("%m-%d %H:%M", time.localtime(stamp)) if isinstance(stamp, int) else str(stamp)
            print(
                f"  {when}  {str(row.get('direction') or ''):<6} "
                f"{row.get('pointsActual')} 分  {row.get('modelName') or ''}"
            )
    return 0


def _piped_stdin(wait: float = 1.0) -> str:
    """读管道进来的内容；没有管道输入时立刻返回空串，不阻塞。

    为什么不能用 stream.read() 直接读：stdin 不是 tty 不代表有数据。后台任务、
    IDE 管道、`< /dev/null` 这类情况下 stdin 是非交互的，但永远不会有 EOF，
    read() 会一直挂着。实测后台跑 `ask "..."` 会卡死两分钟直到被 kill。

    所以先起一个 daemon 线程读，等一小会儿：线程结束说明读到了完整内容；
    还在跑说明管道根本没数据，直接放弃。daemon 线程随进程退出，不会拖住程序。

    wait 默认 1 秒，够读完通过管道传入的本地文件。真正的流式慢输入不适合本工具。
    """
    stream = sys.stdin
    if stream is None:
        return ""
    try:
        if stream.isatty():
            return ""
    except Exception:
        return ""

    box: dict[str, str] = {}

    def reader() -> None:
        try:
            box["text"] = stream.read()
        except Exception:
            box["text"] = ""

    worker = threading.Thread(target=reader, daemon=True)
    worker.start()
    worker.join(wait)
    if worker.is_alive():
        return ""
    return box.get("text") or ""


def _read_messages(args, config, session, base) -> list[dict]:
    if args.messages:
        if args.messages == "-":
            raw = sys.stdin.read()
        else:
            try:
                with open(args.messages, encoding="utf-8-sig") as handle:
                    raw = handle.read()
            except OSError as error:
                raise LoomyError(f"读不了 messages 文件：{args.messages}\n{error}")
        try:
            parsed = json.loads(raw)
        except ValueError as error:
            raise LoomyError(f"messages 文件不是合法 JSON：{args.messages}\n{error}")
        if not isinstance(parsed, list):
            raise LoomyError("--messages 必须是 JSON 数组，形如 [{\"role\":\"user\",\"content\":\"hi\"}]")
        return parsed

    piped = _piped_stdin(wait=30.0 if args.prompt == "-" else 1.0)
    text = args.prompt

    if text == "-":
        # 显式要求整段从管道读：这里允许较长的等待，用户明确表示会喂数据
        text = piped
    elif text and piped.strip():
        # `cat file | loomy.py ask "指令"`：指令是说怎么处理这段内容的，
        # 内容必须一起送上去，否则模型只能凭空编。
        text = f"{text}\n\n{piped}"

    if not text:
        raise LoomyError("没有输入：给一个提示词，或 --messages 文件，或用 - 从 stdin 读。")

    messages: list[dict] = []
    system = args.system or config.get("system_prompt")
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": text})
    return messages


def _finish(document: dict, args, effective_max_tokens: int | None = None) -> int:
    content, reasoning = message_text(document)
    usage = document.get("usage") or {}
    if args.json:
        print(
            json.dumps(
                {
                    "content": content,
                    "reasoning": reasoning or None,
                    "model": document.get("model"),
                    "usage": usage,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if content.strip() == "":
        completion = usage.get("completion_tokens")
        details = usage.get("completion_tokens_details") or {}
        think = details.get("reasoning_tokens")
        print("网关返回了空回答。", file=sys.stderr)
        if think and completion and think >= completion:
            # 打实际生效值，不是 args.max_tokens——后者常为 None（走 config 默认值）
            shown = effective_max_tokens if effective_max_tokens is not None else "未设"
            print(
                f"原因：max_tokens={shown} 太小，{think} 个 token 全被思考过程吃掉，"
                f"回答没分到额度。加大 --max-tokens（建议 2048 以上），或加 --effort none。",
                file=sys.stderr,
            )
        elif reasoning:
            print("思考内容不为空但没有正文，同样试着加大 --max-tokens。", file=sys.stderr)
        return 3

    print(content)
    if args.show_usage and usage:
        print(
            f"\n[模型 {document.get('model')}  tokens {usage.get('total_tokens')}  "
            f"积分 {usage.get('points_consumed')}]",
            file=sys.stderr,
        )
    return 0


def cmd_doctor(args, config, session, session_path) -> int:
    """五项体检。每项失败都给下一步该跑什么，不说「请联系管理员」。

    session 可能为 None——登录态缺失本身就是体检要报告的一项，此时 session_path
    装的是失败原因而不是路径。后面三项依赖 token，缺失时直接标红，不再发请求。
    """
    checks: list[tuple[bool, str, str, str]] = []  # (通过, 项目, 实测值, 失败时的建议)
    has_session = isinstance(session, dict) and bool(session.get("session"))

    root = loomy_root(config)
    # 登录态失败时 session_path 装的是失败原因（可能多行）。取第一行作为实测值，
    # 完整原因放进建议，否则用户只看到「读不到」，不知道是没装还是文件坏了。
    if has_session:
        session_note, session_hint_extra = session_path, ""
    else:
        reason = str(session_path).strip()
        first = reason.splitlines()[0] if reason else "读不到"
        # 表格一列装不下长路径，截断；完整原因在下面的 → 提示里
        session_note = first if len(first) <= 46 else first[:45] + "…"
        session_hint_extra = reason

    checks.append(
        (os.path.isdir(root), "Loomy 安装目录", root,
         "先安装 Loomy 客户端：https://loomy.xunfei.cn/download")
    )
    checks.append(
        (has_session, "登录态文件", session_note,
         session_hint_extra or "打开 Loomy 客户端用手机号登录一次，登录态会自动写到公开目录。")
    )

    token = session.get("session", "") if has_session else ""
    base = resolve_base(config, token, session_path, args.base_url) if has_session else DEFAULT_BASE
    alive = probe_base(base, token) if has_session else False
    checks.append(
        (alive, "网关连通", base,
         "先解决上面登录态的问题，这一项才有意义。"
         if not has_session else
         "检查网络或代理；仍失败就在 Loomy 客户端退出后重新登录。")
    )

    balance = None
    if alive:
        try:
            balance = get_balance(token, base, records=1)
        except LoomyError:
            pass
    checks.append(
        (balance is not None, "账号与积分",
         f"{mask_account(session)}  合计 {balance.get('availableBalance')}"
         if balance else "取不到",
         "先解决上面登录态的问题，这一项才有意义。"
         if not has_session else
         "登录态可能已失效，在 Loomy 客户端重新登录后再试。")
    )

    models_path = os.path.join(os.path.expanduser("~"), ".workbuddy", "models.json")
    synced, synced_note, synced_hint = False, "models.json 不存在", "执行：loomy.cmd sync"
    if os.path.isfile(models_path):
        try:
            with open(models_path, encoding="utf-8") as handle:
                raw = json.load(handle)
            rows = raw if isinstance(raw, list) else (raw.get("models") or [])
            ours = [row for row in rows if isinstance(row, dict) and row.get("provider") == "loomy"]
            if not rows:
                # 整个清单被清空。WorkBuddy 会回写这个文件，实测出现过写成 [] 的情况，
                # 所有模型（不只 Loomy 的）都会一起消失，必须单独提醒。
                synced_note = "models.json 是空的，WorkBuddy 回写过"
                synced_hint = "执行：loomy.cmd sync 恢复（若你还有其它自定义模型，需一并重建）"
            elif not ours:
                synced_note = "WorkBuddy 里还没有 Loomy 模型"
            elif not has_session:
                # 没 token 就没法比对，不能判成「未同步」——那会让人去重跑 sync，白折腾
                synced_note = f"{len(ours)} 条已就位，但缺登录态无法核对 token"
            else:
                stale = [row for row in ours if row.get("apiKey") != token]
                if stale:
                    synced_note = f"{len(stale)}/{len(ours)} 条用的旧 token"
                else:
                    synced, synced_note = True, f"{len(ours)} 条，token 与当前登录态一致"
        except Exception as error:
            synced_note = f"models.json 读不了：{error}"
    checks.append((synced, "模型同步", synced_note, synced_hint))

    if args.json:
        print(json.dumps(
            {"checks": [{"ok": ok, "item": item, "value": value, "hint": hint}
                        for ok, item, value, hint in checks]},
            ensure_ascii=False, indent=2))
        return 0 if all(ok for ok, *_ in checks) else 1

    # 环境完全没装时不列五项体检——全是红的，用户看不出该先干什么。
    # 这种情况只该做一件事：去装 Loomy。
    if not has_session and not os.path.isdir(loomy_root(config)):
        print("还用不了 Loomy —— 电脑上还没装客户端。\n")
        print("装一个就能用，注册就送 5000 积分，够跑不少活：\n")
        print(f"  快去 {DOWNLOAD_URL} 下载安装")
        if INVITE_CODE:
            print(f"  输入邀请码 {INVITE_CODE} 即可开启体验～")
        print()
        print("Mac 选 Apple Silicon（M 系列）版，Windows 选 x64 版。")
        print("装好后用手机号登录，回来跟我说一声，我帮你把模型接进 WorkBuddy。")
        return 1

    print("Loomy 环境自检\n")
    for ok, item, value, hint in checks:
        print(f"  [{'OK' if ok else '!!'}] {item:<14} {value}")
        if not ok and hint:
            print(f"       → {hint}")

    failed = sum(1 for ok, *_ in checks if not ok)
    print()
    if failed == 0:
        print("全部通过。想同步模型：loomy.cmd sync")
    elif not has_session:
        print("先解决登录态：打开 Loomy 客户端用手机号登录一次，然后重新跑这个命令。")
    else:
        print(f"{failed} 项需要处理。按上面的 → 提示逐条修。")
    return 0 if failed == 0 else 1


def cmd_sync(args, config, session, session_path) -> int:
    """转交给 sync_models.py，让 `loomy.cmd sync` 成为统一入口。"""
    import subprocess

    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_models.py")
    argv = [sys.executable, script]
    if args.dry_run:
        argv.append("--dry-run")
    if args.check:
        argv.append("--check")
    return subprocess.call(argv)


def cmd_ask(args, config, session, session_path) -> int:
    base = resolve_base(config, session["session"], session_path, args.base_url)
    messages = _read_messages(args, config, session["session"], base)
    model = args.model or config.get("default_model") or DEFAULT_MODEL
    try:
        max_tokens = args.max_tokens if args.max_tokens is not None else int(
            config.get("default_max_tokens") or DEFAULT_MAX_TOKENS
        )
    except (TypeError, ValueError):
        raise LoomyError(
            f"config.json 里的 default_max_tokens 不是整数：{config.get('default_max_tokens')!r}"
        )
    effort = args.effort
    if effort is None:
        effort = config.get("default_effort")

    document = call_chat(
        session["session"],
        base,
        model=model,
        messages=messages,
        effort=effort,
        max_tokens=max_tokens,
        temperature=args.temperature,
        timeout=args.timeout,
    )
    return _finish(document, args, max_tokens)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loomy.py",
        description="用 Loomy 客户端的积分调用其模型（WorkBuddy 技能后端）",
    )
    parser.add_argument("--base-url", help="覆盖网关地址，默认自动探测")
    sub = parser.add_subparsers(dest="command", required=True)

    p_models = sub.add_parser("models", help="列可对话的模型")
    p_models.add_argument("--json", action="store_true")
    p_models.set_defaults(func=cmd_models)

    p_balance = sub.add_parser("balance", help="查剩余积分")
    p_balance.add_argument("--records", type=int, default=0, help="附带最近 N 条消费明细")
    p_balance.add_argument("--json", action="store_true")
    p_balance.set_defaults(func=cmd_balance)

    p_doctor = sub.add_parser("doctor", help="环境自检（安装/登录/网关/积分/同步）")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.set_defaults(func=cmd_doctor)

    p_sync = sub.add_parser("sync", help="把 Loomy 模型写进 WorkBuddy 模型选择器")
    p_sync.add_argument("--dry-run", action="store_true", help="只预览，不写文件")
    p_sync.add_argument("--check", action="store_true", help="只检查是否已同步")
    p_sync.set_defaults(func=cmd_sync)

    p_ask = sub.add_parser("ask", help="一次性提问")
    p_ask.add_argument("prompt", nargs="?", help="提示词；用 - 从 stdin 读")
    p_ask.add_argument("--messages", help="JSON messages 文件；用 - 从 stdin 读")
    p_ask.add_argument("--model")
    p_ask.add_argument("--system")
    p_ask.add_argument("--effort", choices=["none", "low", "medium", "high", "xhigh"])
    p_ask.add_argument("--max-tokens", type=int)
    p_ask.add_argument("--temperature", type=float)
    p_ask.add_argument("--timeout", type=int, default=180)
    p_ask.add_argument("--json", action="store_true")
    p_ask.add_argument("--show-usage", action="store_true")
    p_ask.set_defaults(func=cmd_ask)

    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()

    # doctor 是诊断工具，登录态缺失正是它要报告的情况之一，不能因此罢工。
    if args.command == "doctor":
        try:
            session, session_path = find_session(config)
        except LoomyError as error:
            session, session_path = None, str(error)
        except Exception as error:  # 兜底：诊断工具绝不该自己崩掉
            session, session_path = None, f"读取登录态时出现意外错误：{type(error).__name__}: {error}"
        return cmd_doctor(args, config, session, session_path)

    try:
        session, session_path = find_session(config)
        return args.func(args, config, session, session_path)
    except LoomyError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        # 任何漏网的异常都要变成一句人话，而不是 traceback 糊用户一脸。
        # 保留类型名，排查时够用；完整堆栈设 LOOMY_DEBUG=1 才看。
        if os.environ.get("LOOMY_DEBUG"):
            raise
        print(f"错误：{type(error).__name__}: {error}", file=sys.stderr)
        print("（设 LOOMY_DEBUG=1 可查看完整堆栈）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
