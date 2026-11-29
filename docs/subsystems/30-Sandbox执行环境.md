# 04k · Sandbox 执行环境与诊断

## 本章结论

`engine/sandbox/` 将命令执行与 OS 级隔离、硬链接预检和环境诊断收口在一个独立子包内，**严格不依赖 `engine/safety/` 或 `server/`**（与安全策略共享的敏感路径规则来自 `common/sensitive_rules.py`）。

它同时覆盖 **macOS Seatbelt** 与 **Linux Bubblewrap (`bwrap`)** 两大 OS 沙箱后端，默认 **fail-closed（不可用即拒绝、默认断网）**，并通过 `smith doctor` / `/doctor` 提供静态检查与 8 项活体探测。它作为 OS 级纵深防线，与 [23 · 工具与安全体系](23-工具与安全.md) 中的 `ToolGuard`、审批与污点追踪互补而不互相替代。

## 总体架构

```mermaid
graph LR
    C["Approved shell call"] --> G["ToolGuard (safety)"]
    G --> F["factory.py / SandboxProfileConfig"]
    F --> P["preflight.py (Hardlink inode check)"]
    P --> B1["macos_seatbelt.py (sandbox-exec)"]
    P --> B2["linux_bwrap.py (bwrap)"]
    P --> B3["Unavailable / DegradedHost"]
    B1 --> H["host.py (LocalExecutionEnvironment)"]
    B2 --> H
    B3 --> H
    H --> O["process group + bounded stdout/stderr"]
    O --> R["CommandResult"]
```

## 目录与职责（8 个模块）

| 文件 | 行数 | 设计职责 | 核心对象 |
| --- | ---: | --- | --- |
| `config.py` | 587 | 用户级 `~/.agent-smith/config.yaml` 中 `sandbox:` 配置解析与路径校验（绝不读项目内配置；拒绝 `/`, `$HOME`, `~/.ssh`, `~/.agent-smith` 等宽泛或凭据路径） | `SandboxProfileConfig`、`validate_configured_root()` |
| `policy.py` | 200 | 沙箱访问策略模型与默认策略构造（读写根、只读工具链/缓存共享、网络模式） | `SandboxPolicy` |
| `factory.py` | 111 | 后端选择与 fail-closed 降级：`auto` 在 macOS 选 Seatbelt、Linux 选 `bwrap`；缺失时默认返回拒绝执行的不可用环境，仅显式配置 `fallback_policy: host_with_approval` 时退回需审批的降级宿主执行 | `create_sandbox_environment()`、`UnavailableSandboxEnvironment`、`DegradedHostSandboxEnvironment` |
| `host.py` | 363 | 唯一拥有子进程生命周期的执行器：独立进程组、timeout/cancel 整组终止、头尾保留的 10 KiB 输出上限、经 `use_output_delta_callback` 实时推送 stdout/stderr 分片 | `ExecutionEnvironment`、`LocalExecutionEnvironment`、`CommandResult` |
| `macos_seatbelt.py` | 474 | macOS `/usr/bin/sandbox-exec` deny-by-default SBPL 轮廓生成，复用 `common.sensitive_rules.build_sbpl_sensitive_deny_clauses()`，支持按调用网络门控 | `MacOSSeatbeltEnvironment` |
| `linux_bwrap.py` | 967 | Linux `bwrap` 7 阶段挂载顺序、`$HOME` tmpfs 屏蔽、mode-0000 哨兵黑洞化敏感文件、`--unshare-net` 环回网络与 Ubuntu 24.04+ AppArmor userns 检测 | `LinuxBwrapEnvironment`、`detect_bwrap_availability()` |
| `preflight.py` | 227 | 多根目录硬链接 inode 预检与目录指纹缓存，拦截通过硬链接逃逸或指向受保护文件的绕过 | `HardlinkPreflightCache` |
| `doctor.py` | 1114 | 离线/在线诊断引擎，驱动 `smith doctor` CLI 与 `/api/agent/doctor`、`/api/agent/doctor/probe`（8 项活体探测） | `run_doctor()`、`run_doctor_async()` |

## 核心设计

### 1. 默认 Fail-Closed 与仅读用户级配置

`SandboxProfileConfig` 仅从用户级 `~/.agent-smith/config.yaml` 读取，绝不接受项目仓库内的沙箱配置（防止恶意仓库自行放宽隔离）。关键默认值：
- `backend: "auto"`（macOS → Seatbelt，Linux → `bwrap`）
- `fallback_policy: "deny"`（无可用沙箱时不静默裸奔，除非用户显式改为 `host_with_approval`，且会通过 `ToolGuard.set_sandbox_degraded(True)` 升级审批与提示 `[NO OS SANDBOX]`）
- `default_network: "none"`（按调用网络门控：`shell` 工具默认断网，需模型显式传 `network=true` 并经 `sandbox_network` 审批放行）
- `auto_detect_caches: false`、`auto_detect_toolchains: true`

### 2. 跨平台 OS 隔离

- **macOS (`macos_seatbelt.py`)**：deny-by-default SBPL；`WORKSPACE` 通过 `-D` 参数传入配合 `regex-quote`，阻断路径字符注入；敏感路径与私钥正则直接由 `common/sensitive_rules.py` 生成（POSIX ERE），保证 Python 策略层与内核轮廓一致。
- **Linux (`linux_bwrap.py`)**：通过 `bwrap` 构造隔离挂载命名空间与 `$HOME` tmpfs 遮蔽，对凭据目录与敏感文件挂载 mode-0000 哨兵阻断读取，使用 `--unshare-net` 控制外网访问，并显式探测 Ubuntu 24.04+ AppArmor userns 限制给出可诊断错误。GitHub Actions CI 在 `ubuntu-latest` 上安装真实 `bubblewrap` 并运行活体隔离测试。

### 3. 子进程可取消、输出有界且实时流式透传

`LocalExecutionEnvironment` 以独立进程组启动命令，在超时或 Run 取消时向整组发信号并在宽限期后强杀，随后 drain/cancel 读取协程；stdout/stderr 终态汇总上限为 10 KiB（保头保尾截断），防止失控命令撑爆内存或污染上下文。同时在命令运行期间支持通过 `use_output_delta_callback` 实时推送 stdout/stderr 增量分片（映射为 `TOOL_OUTPUT_DELTA` 事件），让长耗时命令在终端可见实时进度。

### 4. `smith doctor` 与活体探测

`doctor.py` 同时支持独立 CLI（`smith doctor [--json] [--no-probe] [--cwd <dir>] [--check-llm]`）和服务端 API（`GET /api/agent/doctor` 静态检查、`POST /api/agent/doctor/probe` 含 8 项活体沙箱边界探测），检查内容涵盖 `~/.agent-smith` 权限（`0o700`）、配置合法性、审计哈希链完整性、沙箱后端可用性及真实隔离效果。

## 调用链与失败语义

```text
ToolRegistry → ToolPolicy / ToolGuard / Approval (ApprovalScope) → ExecutionEnvironment.execute
execute → HardlinkPreflight → OS Sandbox (Seatbelt / bwrap) → host.py process group → CommandResult
timeout / cancel → signal process group → drain/cancel readers → failure result/event
```

| 情况 | 结果 |
| --- | --- |
| timeout 或取消 | 终止整个进程组并清理 reader task |
| 输出超过 10 KiB | 头尾保留截断，记录已读总量 |
| 受保护路径或硬链接逃逸 | 在 preflight / guard / OS sandbox 层拒绝，不启动命令 |
| 无可用 OS 沙箱 | 默认 `deny` 拒绝；仅显式配置 `host_with_approval` 时降级为需审批的宿主机执行 |
| `shell` 未请求联网却访问外网 | 沙箱阻断并返回提示，引导在必要时显式使用 `network=true` 发起审批 |

## 自测题

1. 为什么 `SandboxProfileConfig` 绝不从项目目录读取，且默认 `fallback_policy` 为 `deny`？
2. 为什么取消时必须处理进程组而不是只调用 `proc.kill()`？
3. 为什么 Seatbelt / `bwrap` 与 `ToolGuard` 需要共享 `common/sensitive_rules.py`？
