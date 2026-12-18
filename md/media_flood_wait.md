# 媒体请求限流与恢复

`MediaUtils` 的 Telethon 媒体发送、历史查询、实体解析和消息删除共用一个请求锁。
默认每次 Telethon 方法调用完成后间隔 5 秒；FloodWait 时保存服务器要求的等待时间，加 2 秒缓冲，
所有经过此入口的媒体 worker 暂停请求，之后仅重试触发限流的那次 RPC。
这个锁不阻塞 asyncio 事件循环，也不包含 main.py 和 HumanBotOperator 独立发起的请求。
同一用户账号应只运行一个媒体队列实例；多个进程不会共用内存中的锁。

SwitchBot 每轮冷却发送一条告警，包含请求类型、阶段、实际目标、消息用途、文件任务、恢复时间和排队数量。
日志为 `[media-rate]`；恢复时间使用应用时区。`target` 是实际目标 ID 或尚未解析的用户名，
不是任务中的原始请求用户。`purpose` 用于区分 `bot_start`（唤醒）、
`bot_handshake`（握手）、`source_fetch_failed`（来源获取失败提示）、
`file_missing` / `doc_missing`（文件缺失提示）、`media_send_failed`（发送失败提示）。
其他调用以方法名作为用途；解析目标时用途带 `resolve:` 前缀。日志不输出消息正文或实体访问哈希。

## 配置

可在 CONFIGURATION JSON 或对应环境变量中设置：

| JSON 键 | 环境变量 | 默认 |
| --- | --- | --- |
| media_request_interval | MEDIA_REQUEST_INTERVAL | 5 秒 |
| media_backup_interval | MEDIA_BACKUP_INTERVAL | 30 秒 |
| media_queue_path | MEDIA_QUEUE_PATH | cache/media_queue_用户ID_BotID.sqlite3 |

文件编号请求和两个备份 bot 的任务存入 SQLite。备份每次发送后至少间隔 30 秒，
优先处理用户请求，按文件编号和备份目标去重；没有文件编号时按来源消息和目标去重。
成功备份记录保留，以免重启后重复备份。备份重新读取来源消息，来源删除后会失败。
相同用户、文件编号、回复消息的同时请求合并；不同用户仍分别接收文件。
同一来源 bot 的成功文件获取结果缓存 60 秒，成功唤醒 bot 后冷却 5 分钟。

文件从来源 bot 获取后，任务继续等待 file_records 更新，完成最终发送后才移除。
普通异常最多尝试 3 次，重试间隔为 120、240 秒；失败记录保留并发送告警。
再次提交相同请求可重新尝试失败任务。FloodWait 在 RPC 内等待，不消耗这 3 次重试。
队列最多保存 1000 个待处理任务，满时拒绝新增任务。

## 部署与排查

Render 等容器部署需要把 MEDIA_QUEUE_PATH 指向持久化磁盘。
仅保存在容器默认目录的文件，不能保证在重新部署后保留。
可以只读查询状态，不要在运行期间删除数据库或修改冷却时间：

```sql
SELECT kind, state, COUNT(*) FROM jobs GROUP BY kind, state;
SELECT job_key, attempts, error FROM jobs WHERE state = 'failed';
SELECT name, value FROM settings;
```

已有的历史日志无法自动转为待处理任务；上线后可在原 FloodWait 冷却结束后重新提交。
发生崩溃时采用至少一次处理：如果 Telegram 已发送成功而本地尚未记录完成，恢复后
可能重复发送。文件编号请求和备份之外的主目标、镜像任务仍使用现有内存流程，
但经过同一个限流入口。限流阈值由 Telegram 决定，固定间隔不能保证完全不再限流。
