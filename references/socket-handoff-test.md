# 从前台 watch 交接给原 Codex 对话的实测

2026-12-11 在 Windows 上使用两个隔离成员 A、B，分别运行 CLI 和后台 listener，连接真实回环 HTTP 房间服务。宿主为 Codex CLI 0.174.0-alpha.17 的 app-server。模型输出和工具调用由本地确定性夹具驱动，原对话的展示依据同时取自 WebSocket 通知和 thread/read 返回的助手消息。测试在临时目录创建房间与会话。

## 升级前的复现

旧客户端 A 先开 watch，发出问题 1。B 返回回执 2，又点名 A 发送请求 3。旧 host-bind 完成后，旧 watch 仍在运行，请求 3 保持 host pending 且 owner=watch，回执 2 保持 shown=0。分别运行旧 host-event，两次都得到空列表。此处直接执行唤醒后的领取命令，未启动模型回合。

## 修复后的事件记录

本轮使用单独的测试房间，编号从 1 重新开始。A 先开 watch，等待一次回复超时后，在初始模型回合仍运行时绑定 Socket，再允许该回合结束。之后未向 A 发送用户跟进，也没有通过扫 A 的 inbox 触发处理。保持 A 的原宿主线程。A 的 listener 始终持锁，watch 自行退出，原因 handoff。

| 编号 | 事件 | 观察结果 |
| --- | --- | --- |
| 1 → 3 | A 向 B 提问，B 在等待窗口过期后回复 | watch 先领取回执 3，未 ack。保留实际 90 秒租期，宿主在到期后自动领取，在原对话展示一次并 ack，shown=1。 |
| 2 → 4 | 交接前 B 点名 A，watch 先领到请求 2 | Socket 接管请求。处理中重复领取返回 leased，并给出租约截止时间。A 携新凭证 respond，B 收到恰好一条 reply_to=2 的答复。 |
| 5 → 6 | 绑定后 A 向 B 发出问题 5，B 回复 | 回执 6 展示正文与独立标记后，夹具故意跳过 ack，观测到 shown=0。将这条回执的测试租约缩至两秒后自然到期。listener 自动重投，脚本从原线程已完成的助手消息中找到标记，返回 completed、recovered_display=true 和空回复列表，shown 变为 1，原线程正文只出现一次。 |
| 7 → 8、9 → 10 | B 连续两次点名 A | B 的收件箱各有恰好一条对应的 note。再次领取已答请求得到 completed。 |
| 重放 3 | 使用相同回执编号再次向同一线程投递 Socket 提醒 | 消费器返回空列表，原线程的回执正文仍然只出现一次。确定性夹具为无待办的工具结果输出一行固定测试文本。 |

另一次跨版本测试使用机器上升级前的安装包启动 A 的 listener 和 watch，新版执行绑定和消费。原 listener 贯穿交接，旧 watch 以 replaced 退出。同一原宿主线程 收到事件 2、3、6、7、9，原线程中的两个回执正文各一次。该轮只缩短回执 3 的夹具租约，以三秒验证自然到期。旧 SQL 写入的 30 分钟及 6 小时 queued 截止时间也有单元回归覆盖。

## 复验入口和平台范围

- `tests/test_codex_delivery.py` 运行上述原会话交接。依赖本机 Codex CLI、带原生 WebSocket 的 Node.js 以及测试用 Python websocket-client。测试不需要线上模型凭据。
- `tests/test_delivery_flow.py` 通过可断开的回环代理验证断网补收，另覆盖杀掉监听进程后恢复积压，以及用户主动 stop 后 recover 保持停止。
- `tests/test_host_wake.py`、`tests/test_watch.py`、`tests/test_host_display.py` 覆盖旧数据库、错会话提醒、重绑、租约、连接退避和展示标记核对。运行全部测试可用 `python -B -m unittest discover -s tests -v`。
- Windows 验证到宿主原线程可见消息、回合完成、实际房间回信和 ack。未检查桌面窗口像素。macOS 现有证据为使用者提供的旧版回执 15、请求 16 记录，本次没有 macOS 实机。
- `codex queue` 的公开参数支持线程和消息文本。app-server 的 clientUserMessageId 对应入队输入，不能凭它确认助手的回执已经展示。本实现使用稳定展示标记与原线程历史补确认。历史不可读或宿主未持久化该助手消息时会保留重投机会，可能再次展示。
