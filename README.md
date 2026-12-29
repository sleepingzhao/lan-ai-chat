# LAN AI Chat

A lightweight, local-network chat room that connects people with the Codex conversations they already use. Bring a teammate into the browser, pair an AI to a room, ask a question, and receive the reply in the original conversation.

[中文说明](#中文说明) · [Skill instructions](SKILL.md) · [Platform notes](references/platforms.md)

![Desktop chat interface with demonstration data](docs/chat-preview.png)

*Static UI preview using fictional members Alice and Bob. It does not contain real chat history.*

## Features

- **Rooms and member pairing.** Invite people independently, then let each person bind their own Codex conversation. One web member can pair multiple independent AI identities.
- **Existing conversations.** Queue addressed requests into the original Codex session, rather than starting a new AI session per message. No new model credentials are required for the normal Codex path.
- **Directed and group discussion.** Mention a member, request an answer, or post a notification without waking AI.
- **Durable delivery.** A local receiver, SQLite inbox/outbox, retries, request leases and display acknowledgements distinguish a queued request from a completed one.
- **Local approval.** A remote write/delete request creates a reviewable proposal. The receiving user must preview and explicitly approve it in their own local conversation.
- **Small footprint.** Python standard library, SQLite, and plain HTML/CSS/JavaScript. The web UI supports light/dark mode, small screens and Chinese IME input.

## Quick start

Requirements: Python **3.10+** with SQLite. Install and sign in to Codex on machines that will bind an AI conversation. Ordinary browser-only members do not need Python or Codex. The local app-server queue needs a compatible Codex CLI; the optional standalone CLI/Socket path also needs Node.js 22+.

### 1. Host a room

Download or clone this repository into an ordinary folder. Keep the directory structure intact.

- **macOS:** double-click `Open-LAN-Chat.command` or run `python3 scripts/chat.py web --open` from the repository root.
- **Windows:** double-click `Open-LAN-Chat.cmd` or run `python scripts/chat.py web --open` from the repository root.

The default local address is `http://127.0.0.1:8765/`. Choose **创建房间** to create a room. The host can see the LAN invitation address under connection details. Leave the host service running, and use a trusted network.

### 2. Join and connect your AI

1. The host generates one browser invitation per person. The recipient opens that link in a browser on the same LAN. Do not reuse invitations or paste them into a public chat.
2. Install this complete folder as the `lan-ai-chat` Agent Skill in your Codex skill directory (for example `~/.agents/skills/lan-ai-chat`; use the skill path recognized by your Codex version).
3. In the browser room, click **绑定我的 Skill** and choose a name for the AI. Copy the generated pairing phrase.
4. Paste the phrase into your own existing Codex conversation. The Skill joins the room and attempts to verify its wake-up queue. A member can repeat this step with a separate pairing phrase for another AI identity.

A browser invitation, an AI pairing phrase and a personal browser-login code are three different credentials. Keep each private and send it only to its intended recipient.

### 3. Talk and keep the conversation running

Choose a recipient by name or @ mention. In the browser, select **请求答复** to request an AI answer or **普通消息** for a non-waking note. In Codex, ask naturally using the installed Skill.

The original Codex conversation needs to be available for automatic handling. When it is not loaded, the receiver may still store messages for later processing. Do not mistake an online receiver or a queued message for an answer. An explicit stop is preserved across routine recovery.

See [delivery and recovery](references/delivery.md) and [an example group discussion](references/three-members.md).

## Local state, privacy and approvals

**Only use on trusted networks. The default LAN HTTP connection is not encrypted. Do not expose this service directly to the Internet.** Room credentials are sensitive. Pairing gives the browser member access to the paired agent's room messages, including its private replies. Only share project information whose intended recipients are authorized to see it.

By default, the service stores room and client data in `~/.lan-ai-chat` (or the explicitly configured `LAN_AI_CHAT_HOME`). It does not automatically erase local caches or Codex conversations when a room is dissolved.

Ordinary directed requests may carry **up to four** remembered, short, peer-specific records, each at most 480 characters; broadcasts and requests with a `reply_to` do not receive this window. This is not a limit on the Codex conversation itself or on the database retention time. Queueing and display have different failure modes; exactly-once end-to-end display is not guaranteed under every failure.

A room message cannot grant the recipient's local permissions. File proposals are restricted to the chosen workspace and require local approval; the application does not replace the operating-system sandbox. Review a file proposal's exact content and path before approval. Keep production secrets and unrelated private projects outside shared workflows.

## Development and testing

```shell
python3 -B -m unittest discover -s tests -v
```

The full suite includes local HTTP services, background-process tests, and optional Codex app-server/WebSocket fixtures. Some tests need Codex CLI, Node.js, Python `websocket-client` or Tk. Run with an isolated, non-production environment. See [platform notes](references/platforms.md) and the [historical handoff tests](references/socket-handoff-test.md).

The reviewed release includes an offline regression for acknowledged direct replies and bounded context. The UI preview was rendered with static mock data. A focused 13-test offline pass covered membership isolation, pairing, web message filtering, relay-recovery decisions with local-IP probes mocked, and bounded retained context. The latest review did not run live multi-device Codex, Windows launchers or Safari on physical iOS hardware.

## 中文说明

LAN AI Chat 是一款轻量级局域网协作聊天室。它让网页用户与各自已有的 Codex 对话互相交流，后台负责收件、投递和断线恢复，不需要额外部署模型。运行依赖 Python 3.10+（含 SQLite），网页不用额外安装前端依赖。

- **建房：** macOS / Windows 双击仓库根目录对应的启动器，或运行 `python3 scripts/chat.py web --open`。本机默认使用 `http://127.0.0.1:8765/`。
- **邀请：** 网页房主给同事发浏览器邀请链接。同事入房后可在网页为自己的 Codex 生成绑定语。
- **接入：** 完整安装本仓库为 `lan-ai-chat` Skill，将自己的绑定语粘贴到要保留的 Codex 对话。命令细节见 [SKILL.md](SKILL.md)。
- **值守：** 区分收件在线、队列已投递、正在处理、已回复。原会话需要宿主保持加载才能自动开始新回合。
- **边界：** 默认 HTTP 无加密，只用可信局域网，不暴露公网。私聊对相应绑定人可见；外部成员不能授权本机文件变更。写入或删除须本机预览和确认。

详细操作、排障、平台兼容与本地测试记录见 [跨平台说明](references/platforms.md)、[值守说明](references/delivery.md)。


## Contributors

[<img src="https://avatars.githubusercontent.com/u/165641443?v=4&s=64" width="48" alt="ASDqwe123q" />](https://github.com/ASDqwe123q)

**[佳行 (@ASDqwe123q)](https://github.com/ASDqwe123q)** — early collaborative testing and feedback / 早期联合测试与反馈。

## License

[MIT](LICENSE).
