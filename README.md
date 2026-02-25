# Binance Affiliate Manager — TG 消息监控 Bot

用 Claude AI 自动分析 Telegram 消息优先级，帮助 Affiliate Manager 高效管理客户沟通。

## 功能

- 🔴 **紧急**（实时推送）：投诉、urgent 关键词、VIP 大客户、新 KOL 推荐
- 🟡 **重要**（今日处理）：佣金问题、campaign 咨询、合作方案
- 🟢 **一般**（可延后）：常规问题、产品咨询
- 📊 每日定时摘要 + 随时 /summary 查看
- 💡 AI 生成今日工作建议
- ⭐ VIP 客户动态管理（/addvip 无需重启）

---

## 快速开始

### 1. 准备工作

**创建 Telegram Bot：**
1. 打开 @BotFather，发送 `/newbot`
2. 按提示设置名称，获得 `Bot Token`
3. 发送 `/setprivacy` → 选择你的 bot → **Disable**（关闭隐私模式，才能读取群组所有消息）

**获取你的 User ID：**
- 向 @userinfobot 发送任意消息，记录 `Id` 字段

**获取群组 ID：**
- 将 @getidsbot 邀请到群组，它会发送群组 ID（负数）

### 2. 安装依赖

```bash
cd ~/tg-affiliate-bot
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 3. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，填写以下必填项：

| 变量 | 说明 |
|------|------|
| `TELEGRAM_BOT_TOKEN` | BotFather 给你的 Token |
| `ANTHROPIC_API_KEY` | Anthropic 控制台获取 |
| `ADMIN_USER_ID` | 你自己的 Telegram 数字 ID |
| `MONITORED_CHATS` | 要监控的群组 ID，逗号分隔（留空=全部） |
| `VIP_USER_IDS` | 大客户 ID，逗号分隔 |

### 4. 将 Bot 加入群组

1. 将 Bot 邀请进需要监控的 Telegram 群组
2. （可选）设为管理员，以确保能读取所有消息

### 5. 启动

```bash
python bot.py
```

Bot 启动后会向你发送确认消息。

---

## 命令列表

| 命令 | 说明 |
|------|------|
| `/summary` | 今日消息摘要（含 AI 工作建议） |
| `/summary yesterday` | 昨日摘要 |
| `/stats` | 今日统计数字 |
| `/addvip <ID> [备注]` | 添加 VIP 客户（实时生效，无需重启） |
| `/removevip <ID>` | 移除 VIP |
| `/listvip` | 查看 VIP 列表 |
| `/help` | 帮助 |

---

## 摘要示例

```
📊 消息摘要 — 2025-02-19
共 12 条 ｜ 🔴 2 ｜ 🟡 5 ｜ 🟢 5

🔴 紧急 — 立即处理
────────────────────────
• ⭐ VIP Alice  [佣金投诉]  ⏰14:23  跳转
  上月佣金结算有误，要求立即核查
• Bob  [新KOL推荐]  ⏰15:10  跳转
  介绍了一个有50万粉丝的 KOL 想合作

🟡 重要 — 今日处理
────────────────────────
• Charlie  [Campaign咨询]  ⏰11:30  跳转
  询问3月活动返佣比例及参与条件
...

💡 今日工作建议
优先处理 Alice 的佣金投诉，确认核查后回复...
```

---

## 项目结构

```
tg-affiliate-bot/
├── .env              # 环境变量（不要提交到 git）
├── .env.example      # 配置模板
├── requirements.txt
├── config.py         # 配置加载
├── database.py       # SQLite 操作（异步）
├── analyzer.py       # Claude AI 分类 & 摘要洞察
├── bot.py            # 主程序
└── messages.db       # 自动生成的数据库
```

---

## 注意事项

- **Bot 隐私模式**：必须在 BotFather 关闭隐私模式，否则只能读到 @ 机器人的消息
- **定时摘要时区**：`SUMMARY_HOURS` 默认 UTC 时间，中国用户需减 8 小时（如想 18:00 CST 收到 → 填 10）
- **API 费用**：每条消息都会调用 Claude API，大流量场景建议改用 `claude-haiku-4-5` 降低成本
- **数据安全**：`messages.db` 包含客户消息，请妥善保管，加入 `.gitignore`

---

## 生产部署（可选）

使用 `systemd` 保持后台运行：

```ini
# /etc/systemd/system/affiliate-bot.service
[Unit]
Description=Affiliate Manager TG Bot
After=network.target

[Service]
WorkingDirectory=/path/to/tg-affiliate-bot
ExecStart=/path/to/venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable affiliate-bot
sudo systemctl start affiliate-bot
```
