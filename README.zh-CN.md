# DexBell

[English](README.md)

在终端给 Codex Desktop 的新线程或已有线程发送任务，并直接查看回复。

DexBell 是独立的第三方项目，与 OpenAI 无关联。

DexBell 目前仅在 macOS 上验证过，暂不支持原生 Windows。

## 让 Agent 安装

把下面这行复制给 Agent 即可。

```text
请先确认当前系统是 macOS，且 python3 的版本为 3.11 或更高，再从 https://github.com/Abreto/dexbell 获取 DexBell，将 bin/dexbell 安装到 ~/.local/bin/dexbell（权限 755），确保 ~/.local/bin 在 PATH 中。用 dexbell --help 验证并报告结果，不要向 Codex 发送任务。
```

## 安装与配置

DexBell 只有一个脚本，优先支持 macOS，仅使用 Python 3.11+ 的标准库。Codex Desktop 和 Codex CLI 的 app-server 守护进程必须共用同一个 `CODEX_HOME`（默认为 `~/.codex`）。使用 `--worktree` 需要 Git。

在仓库根目录下可直接运行 `./bin/dexbell --help`。如果守护进程没有运行，请用 `codex app-server daemon start` 启动它。

如果想在任意目录下使用 `dexbell`，可以将它安装到本地目录并把该目录加入 `PATH`。

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 bin/dexbell "$HOME/.local/bin/dexbell"
export PATH="$HOME/.local/bin:$PATH"
```

上面的 `export` 仅对当前终端会话生效。如果希望新开的终端也能找到 `dexbell`，可以把这行加入 shell 启动文件。
安装后，可以将下列示例中的 `./bin/dexbell` 替换为 `dexbell`。

## 从只读命令开始

运行 `show` 前，请用 `list` 返回的线程 ID 替换示例中的 ID。

```sh
./bin/dexbell list --limit 5
./bin/dexbell list --cwd . --json
thread=11111111-1111-4111-8111-111111111111
./bin/dexbell show "$thread" --turns 2
```

也可以用完整的线程名称、ID 前缀（至少 8 个字符）或名称片段来指定线程。使用前缀或片段时，必须能唯一匹配一个线程。

`list --cwd` 的结果包含关联工作树中的线程。`show` 会省略线程预览。在文本模式下，`show --full` 还会列出命令、发生变更的路径和工具调用。

## 向 Desktop 发送任务

以下示例会实际提交任务。发送前请核对目标线程。

```sh
./bin/dexbell send "$thread" --message 'Summarize the open questions.'
./bin/dexbell wait "$thread" --timeout 600
```

`send` 会将消息加入队列并唤醒 Desktop。如果守护进程已持有该线程，消息就由守护进程处理。使用 `--no-wake` 可以跳过唤醒请求。用 `--message-file FILE` 从 UTF-8 文件读取消息，或用 `--message-file -` 从标准输入读取。

`wait` 会持续跟踪本地会话记录文件（rollout）和消息队列，直到线程空闲。它会忽略子智能体的执行轮次，输出最后一条回复。这条回复可能对应队列中的另一条消息。

## 新建线程

```sh
./bin/dexbell new --cwd . --name "Café notes" --read-only \
  --message 'Summarize the README in three sentences.'
```

`new` 默认使用 `:workspace` 权限模式，指定 `--read-only` 则使用 `:read-only`。Desktop 会沿用上一轮的设置，因此 DexBell 会**额外进行一轮模型对话**，以记录权限和推理强度。这一轮初始化会计入用量。

DexBell 会等待守护进程释放线程（通常约需一分钟），再将任务加入队列并唤醒 Desktop。如果用 `--no-seed` 跳过初始化，Desktop 可能会使用默认设置。

在已有提交的 Git 仓库中，`--worktree` 会在 `$CODEX_HOME/worktrees` 下以当前 `HEAD` 为起点创建一个处于分离头指针状态的工作树，并将该线程登记为工作树的所有者。用 `--base REF` 可以更改起点，用 `--branch NAME` 可以创建分支。

## 在守护进程中运行任务

`--headless` 会跳过初始化、消息排队和唤醒 Desktop 这几个步骤。此模式下无法使用内置浏览器等 Desktop 专属工具。加上 `--wait` 可以等待并获取本轮的最终回复。请等第一轮结束后再运行第二条命令。

```sh
./bin/dexbell new --cwd . --name "Glossary review" --read-only \
  --headless --wait --timeout 300 --message 'List three key terms in README.md.'
./bin/dexbell send "Glossary review" --headless --wait --json \
  --message 'Define each term in one sentence.'
```

`send --headless` 会沿用线程的权限。如果线程正忙、已有消息排队或其他进程持有写锁，它会拒绝提交。如果 Desktop 持有写锁，请先确认任务确实没有提交，再用普通的 `send` 发送。

审批策略和审核者由 Codex 决定。DexBell 会拒绝它收到的所有审批请求。

## 运行结果与故障恢复

| 退出码 | 含义 |
| --- | --- |
| 0 | 命令已完成。即使等待正常结束，本轮执行仍可能失败或被中断。 |
| 1 | 命令出错，包括消息入队后唤醒失败。 |
| 2 | 等待超时或参数解析出错。 |
| 130 | 用户通过键盘中断命令。 |

除 `open` 外，所有命令都支持 `--json`。结果写入标准输出，诊断信息写入标准错误。

- 向 Desktop 提交任务后，查看 `queuedId` 和 `woke`。
- 使用 `wait` 时，查看 `idle` 和 `lastTurn`。
- 使用 `--headless --wait` 时，查看 `turn.status`、`turn.error` 和 `turn.lastAgentMessage`。

两种等待方式的默认超时时间均为 3 小时。`--timeout 0` 表示无限期等待。无界面模式下等待超时会返回 `turnId`，此时 `turn` 为 `null`。

**如果消息已入队但唤醒失败，请勿重发。** 将诊断信息中的线程 ID 代入 `./bin/dexbell open THREAD_ID`，即可打开已有线程，不会添加新消息。DexBell 从不自动重试提交。即使超时或连接断开，任务也可能仍在执行。再次提交前，请用 `show` 查看线程，或用 `wait` 继续等待。

## 兼容性与隐私

DexBell 通过本地 Unix 套接字调用实验性的 app-server 方法。Codex 更新后，协议、会话记录事件或 `codex://` 链接都可能发生变化。设置 `DEXBELL_OPEN` 可以替换 macOS 的 `open` 命令。`DEXBELL_POLL_SECONDS` 控制 `new` 和 `wait` 的轮询间隔，默认为 3 秒。

Codex 可能会将任务发送给配置的模型提供商。文本输出和 JSON 中都可能包含私密消息、路径和命令，分享前请先检查。通过标准输入传入提示词可以避免它们出现在 shell 历史记录中。

运行 `python3 -B -m unittest discover -s tests -v` 可在本地执行测试。测试使用模拟的守护进程、隔离的 Codex 主目录和临时 Git 仓库。

[MIT 许可证](LICENSE)
