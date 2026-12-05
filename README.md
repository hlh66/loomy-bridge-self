# Loomy 额度桥（自用副本）

把讯飞 **Loomy 客户端**里已登录的免费积分，接入 WorkBuddy 的模型额度。
WorkBuddy 额度用完时，选模型下拉里的 **Loomy 模型**，扣的是 Loomy 的积分，WorkBuddy 一分不动。

> 这是本地自用副本，功能与市场版 `loomy-quota-bridge` 完全一致，**无任何付费/许可证校验**，可自由部署、分发。

---

## 一、原理（先看懂再配置）

这个技能不破解、不伪造账号，它做的是"桥接"：

1. 读取本机 Loomy 客户端登录后写出的登录态文件（`auth-session.json`）
2. 用你自己的登录 token，调用讯飞官方 Loomy 网关
3. 把可用模型写进 WorkBuddy 的 `models.json`，模型下拉里出现 `Loomy` 分组

**积分来自你自己的 Loomy 账号**，积分用完需在 Loomy 客户端充值或参加活动补充，技能本身不产生额度。

---

## 二、前置条件

1. **安装 Loomy 客户端**：https://loomy.xunfei.cn/download
   - Windows 选 x64 版，Mac 选 Apple Silicon（M 系列）版
2. **手机号登录**一次（登录框底部的用户协议勾选框要勾上，否则点登录无反应）
   - 登录态会自动写到公开目录：`C:\Users\Public\Loomy\<hash>\userData\auth-session.json`
3. **Python 3.9+**（`loomy.cmd` 会自动探测；也可用环境变量 `LOOMY_PY` 指定）

---

## 三、文件结构

```
loomy-bridge-self/
├── loomy.cmd              # 启动器（PowerShell / cmd / bash 通用）
├── config.json            # 默认模型等配置（可改）
├── SKILL.md               # 技能描述
├── _icon.png              # 图标
├── scripts/
│   ├── loomy.py           # 核心：自检 / 对话 / 余额 / 同步
│   └── sync_models.py     # 把模型写进 WorkBuddy models.json
└── references/
    ├── api.md             # 网关接口说明
    └── getting-started.md # 快速上手
```

---

## 四、使用方法

启动器 `loomy.cmd`，在 bash 里直接调用：

```bash
# 1. 环境自检（安装/登录/网关/积分/同步，五项）
".../loomy-bridge-self/loomy.cmd" doctor

# 2. 把模型同步进 WorkBuddy（首次或重新登录后必须跑）
".../loomy-bridge-self/loomy.cmd" sync

# 3. 查剩余积分
".../loomy-bridge-self/loomy.cmd" balance

# 4. 命令行直接对话（代跑长任务）
".../loomy-bridge-self/loomy.cmd" ask "你的问题" --model Hy4-Flash --max-tokens 1024

# 5. 查看可用模型
".../loomy-bridge-self/loomy.cmd" models
```

### 常用参数

| 参数 | 说明 |
|---|---|
| `--model` | 指定模型，如 `Hy4-Flash`、`DeepSeek-V4.1-Flash` |
| `--max-tokens` | 输出上限。推理模型要给大（2000+），否则思考吃光额度无正文 |
| `--effort` | `none/low/medium/high/xhigh`，推理深度 |
| `--temperature` | 温度 |
| `--json` | 输出 JSON，含 token 用量 |
| `--show-usage` | 显示本次用量 |

---

## 五、模型与倍率（积分消耗）

| 模型 | 倍率 | 特点 |
|---|---|---|
| **Hy4-Flash** | x0.5 | 最快最省，适合总结/翻译/改写，日常首选 |
| GLM-5.3-Flash | x0.8 | 通用 |
| qwen3.8-flash | x0.8 | 中文任务 |
| DeepSeek-V4.1-Flash | x2 | 质量成本平衡，默认推荐 |
| deepseek-v4.1-flash-1017 | x2 | 同上变体 |
| Spark X2.6 | x2.5 | 复杂推理，最贵 |

**速度实测**（同题、`--max-tokens 128`）：Hy4-Flash 约 5 秒；其余推理模型因思考过程吃光额度，需调大 `--max-tokens` 才出正文。

---

## 六、让其他 Agent 使用

1. 让 Agent `git clone` 本仓库
2. 确认本机已装 Loomy 客户端并登录
3. 运行 `loomy.cmd doctor` 自检 → `loomy.cmd sync` 同步
4. 之后即可通过 `loomy.cmd ask` 调用，或把模型接入该 Agent 的模型列表

---

## 七、常见问题

- **自检显示"没装客户端"**：登录态目录 `C:\Users\Public\Loomy` 要在首次登录后才生成，先登录。
- **模型下拉看不到 Loomy 模型**：等 3 秒热加载；仍无则完全退出 WorkBuddy 再启动。
- **回答为空**：推理模型思考吃光 token，加大 `--max-tokens`（如 2048）或重发。
- **HTTP 429 限流**：短时间请求太密，账号被临时压速，等 1~2 分钟再试，勿猛点重试。
- **换账号/重登后鉴权失败**：重跑 `loomy.cmd sync`。

---

## 八、安全说明

- 登录态来自 Loomy 客户端自己写的本地文件，**本仓库不包含任何真实密钥或登录态**。
- 代码无在线鉴权、无机器码校验，纯本地脚本，可自由复制、部署、二次分发。
- 仅用你自己的账号与积分，不修改 Loomy 客户端文件。
