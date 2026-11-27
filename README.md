# astrbot_plugin_daily_reflect 每日回顾

每天定时把当天的对话复盘一遍：压成一句总结、抽出待办与稳定事实，写回长期记忆，并维护一份「未完成事项」清单。失败不打扰聊天，所有异常只在日志里留一行。

## 它做什么

1. **全天记录**：监听指定会话的消息，按天落到 jsonl（只留原文，不做摘要）
2. **定时复盘**：每天固定时间读当天 jsonl，交给模型压成 `{summary, mood, my_mood, energy, focus, facts, todos, closed}`
3. **写回记忆**：总结写进 `events` 域、稳定事实写进 `facts` 域；`todos` 并入 `open_loops.json` 供主动消息插件引用，`closed` 里明确解决的事自动划掉
4. **写心境**：`my_mood / energy / focus` 落到 `mood.json`，配合 [astrbot_plugin_self_model](https://github.com/yuelisaamaa-source/astrbot_plugin_self_model) 注入「此刻的我」

## 命令

| 命令 | 说明 |
|---|---|
| `/今日回顾` | 手动跑一次复盘（平时每晚定时自动跑） |

## 配置

| 项 | 默认 | 说明 |
|---|---|---|
| `session_list` | — | 要复盘的会话列表（`platform:FriendMessage:QQ号`） |
| `reflect_time` | `23:30` | 每天复盘时间 |
| `min_messages` | `6` | 当天消息少于这个数就跳过 |
| `max_chars` | `9000` | 喂给模型的聊天记录最大字符数（取末尾） |
| `keep_days` | `14` | 未完成事项保留天数，超时清理 |
| `push_summary` | `false` | 复盘完是否发一条摘要私聊 |
| `owner_sender_id` | — | 记忆归属的发送者 ID |

## 记忆写入

通过 AstrBot 内置的「添加记忆」API 写入（与 `astrbot_plugin_simple_long_memory` 共用同一个知识库），格式约定为 `memory: <内容>` 行。当日原文复盘后归档为 `.done.jsonl`，避免重复复盘。

## License

MIT
