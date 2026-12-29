# ok-ap-plus 个人二开与上游对齐指南

本仓库是 [`longer-sausage/ok-ap`](https://github.com/longer-sausage/ok-ap) 的个人 `-plus` 扩展仓，遵循 AGPL-3.0 协议。目标是在零侵入、低冲突的前提下，持续自动对齐上游更新，并独立维护个人扩展功能与本机源码运行环境。

## 一、三分支模型与标签规范

### 分支职责

| 分支 | 定位 | 写入规则 |
| :--- | :--- | :--- |
| `main` | 100% 纯净上游镜像 | 仅允许 `--ff-only` 快进对齐 `upstream/main`，严禁提交任何个人改动 |
| `plus` | 稳定发布分支（GitHub 默认分支） | 合入已验证的个人扩展与对齐结果，用于激活定时 GitHub Actions 与打发布标签 |
| `local-dev` | 日常二开分支 | 基于 `plus` 开发新功能与日常调试，验证通过后再合入 `plus` |

### 远端约定

- `upstream`：`https://github.com/longer-sausage/ok-ap.git`（上游默认分支 `main`）
- `origin`：`https://github.com/Weicoz/ok-ap-plus.git`（个人仓库，默认分支 `plus`）

### 版本标签规范

- 上游 release tag 保持原样同步（如 `v0.10.2`）。
- 个人稳定发布标签统一采用 `<上游版本>-plus-YYYYMMDD` 格式（`Asia/Shanghai` 当日，如 `v0.11.3-plus-20261219`），与上游标签天然隔离；严禁强推覆盖已有 tag。

## 二、上游实时对齐机制

### 1. GitHub Actions 自动同步

工作流文件位于 [`.github/workflows/sync-upstream-main.yml`](../.github/workflows/sync-upstream-main.yml)：

- **触发方式**：每 6 小时自动执行一次（`cron: "15 */6 * * *"`），同时支持在 Actions 页面手动触发 `workflow_dispatch`。
- **同步范围**：仅 `--ff-only` 快进更新 `origin/main`，并同步上游新增的 `v*` 标签（自动排除个人 `*-plus.*` 与 `*-plus-*` 标签）。
- **安全边界**：绝不自动修改或强推 `plus` 与 `local-dev`，只在 Step Summary 中输出落后提交数、最新上游 tag 与潜在文件重叠清单。

### 2. 本地一键对齐脚本

脚本 [`scripts/sync_upstream.py`](../scripts/sync_upstream.py) 仅依赖 Python 标准库，支持检查与安全对齐：

```bash
# 检查上游更新、按 ok-ap 模块统计改动范围，并检测本地重叠文件风险
uv run --locked python scripts/sync_upstream.py check

# 输出机器可读 JSON（便于自动化/脚本调用）
uv run --locked python scripts/sync_upstream.py check --json

# 默认采用 rebase 将当前分支对齐到 upstream/main，同时快进本地 main 镜像并跑离线回归测试
uv run --locked python scripts/sync_upstream.py sync

# 使用 merge 策略对齐（适合合并冲突复杂或多人协作分支）
uv run --locked python scripts/sync_upstream.py sync --strategy merge

# 对齐并通过测试后，一并推送 main、上游新 tag 及当前分支（rebase 自动使用 --force-with-lease）
uv run --locked python scripts/sync_upstream.py sync --push
```

说明：

- 工作区存在未提交改动时，`sync` 会直接拒绝执行，防止误覆盖。
- 若对齐过程出现冲突，`sync` 会自动执行 `rebase --abort` 或 `merge --abort` 回滚到干净状态，并输出精确冲突文件清单，方便人工处理。

## 三、低冲突二开原则

1. **优先新增独立文件**：个人同步脚本、启动器、扩展任务与文档优先放在独立文件中，尽量避免直接修改上游核心文件（`src/core/`、`src/gui/`、`src/tasks/` 等）。
2. **用户数据与代码隔离**：运行期配置位于 `configs/`、路线/角色绑定与报告位于 `user_data/`，均由 `.gitignore` 忽略，禁止提交个人账号数据、路径或凭据。
3. **遵循仓库原有工程规范**：任务基类、循环规范（`self.loop`）、国际化与模板制作流程详见根目录 [`AGENTS.md`](../AGENTS.md) 与 [`docs/dev/development.md`](dev/development.md)。
4. **不在 `main` 上直接开发**：始终在 `local-dev`（或特性分支）开发与提交，验证后同步到 `plus`。

## 四、本机 Python 3.12 环境与源码启动

### 1. 初始化依赖环境

本项目锁定 Python 3.12 与 `uv.lock`，禁止手改 `requirements.txt`：

```bash
uv python install 3.12
uv sync --locked
```

### 2. 源码版启动器

- 日常运行：双击或执行根目录 [`ok-ap.cmd`](../ok-ap.cmd)（自动检测管理员权限并提权、清理外层 Python 环境变量、启用 `OK_DISABLE_PYAPPIFY=1`，使用 `.venv\Scripts\pythonw.exe` 启动 `main.py`）。
- 调试运行：执行根目录 [`ok-ap-debug.cmd`](../ok-ap-debug.cmd)（保留控制台窗口，使用 `.venv\Scripts\python.exe` 启动 `main_debug.py` 查看实时日志）。
- 可通过系统用户环境变量 `OK_AP_DIR` 指向当前源码仓库路径，供外部脚本统一发现。

### 3. 代码质量与回归测试

```bash
# 代码检查与格式校验
uv run --locked ruff check scripts/sync_upstream.py tests/test_sync_upstream.py
uv run --locked ruff format --check scripts/sync_upstream.py tests/test_sync_upstream.py
uv run --locked ruff check --select ANN401 scripts/sync_upstream.py tests/test_sync_upstream.py
uv run --locked ty check scripts/sync_upstream.py tests/test_sync_upstream.py

# 运行上游同步工具离线单元测试
uv run --locked python -m unittest discover -s tests -p test_sync_upstream.py

# 运行全量单元测试（避免使用 python -m ok.test.RunTests）
uv run --locked python -m unittest discover -s tests
```

## 五、日常任务结构化脱敏执行台账（plus 扩展）

- **落位**：脱敏真源在 `src/plus/redaction.py`，执行台账在 `src/plus/daily_run_log.py`；
  `src/tasks/daily/daily_task_runner.py` 仅做最小挂接，不改变既有 `final_summary`、
  `failure_details`、退出码、异常传播与 MCP `status.json`/文本日志格式。
- **路径与开关**：默认写入 `logs/okap_daily_runs.jsonl`，可用环境变量 `OKAP_RUNS_LOG`
  覆盖路径、`OKAP_RUN_ID` 覆盖运行标识；由 ok-script MCP 驱动时自动识别
  `logs/mcp/<run_id>/run.log` 作为关联日志。
- **记录类型**：每个子任务一条 `subtask`（任务名、`started_at`、`duration_ms`、状态/
  退出码、`error_code`、`error_summary`），每次失败/超时/异常一条 `failure`
  （`failed_task`、错误码、摘要、`run_id`、`log_locator`），每轮一条 `round` 汇总，
  每次运行一条 `run` 汇总；字段对齐 `ap-ops-engine` 的 `runs.jsonl` 最小 Schema。
- **脱敏与容错**：写入前统一脱敏 UID、手机号、邮箱、宿主机用户路径、Token/凭据/密钥、
  私网 IP 等，账号仅保留不可逆短指纹；超 5MB 轻量轮转至 `.1`。写盘或构建记录失败仅向
  stderr 输出脱敏告警，绝不抛出、吞错或改变任务成败判定；失败检测保持原 Fail-Closed
  语义与异常向外传播。
- **验证**：`uv run --locked python -m unittest discover -s tests -p test_daily_run_log.py`。

## 六、导航超时诊断与家园过渡弹窗加固（plus 扩展）

- `UIMixin.ui_goto` 在未知页与超时场景补充脱敏上下文日志（最后识别页、未知页容忍度、
  动作/被拒次数、缺帧与加载帧计数），原异常类型、`Unknown page.`/超时文案与 Fail-Closed
  语义保持不变；`_ui_execute_action` 透传并告警输入后端返回 `False` 的动作。
- `UIMixin` 保留默认空实现钩子（`_handle_transient_overlay`、`_handle_element_particle_cap_overlay`、
  `_begin_transient_overlay_navigation`、`_reset_transient_overlay_state`、
  `_transient_overlay_diagnostics`），不直接导入 plus 模块；由
  `src/patches/transient_overlay_patch.py` 统一挂接 `src/plus/ui_overlays.py`。仅在页面拓扑未命中
  时按严格模板确认关闭家园升级弹窗（点空白安全区）、元素微粒存储上限已满警告框或收获结果页
  关闭叉（复用带亮度门槛的唯一关闭叉校验并限定收获结果页右上角固定区域，遮罩下层暗叉与警告框
  自带关闭叉不点）；存在 `on_unknown` 回调时保持其优先级，单次导航最多触发 4 次真实弹窗点击，
  超限或未知画面不点击并继续按原超时/未知页失败；被节流或检测期间的停止/完成控制信号原样传播。
- 元素微粒上限警告框采用模板 + OCR 双重约束：先命中 `element_particle_cap_warning` 正文模板
  （来自 `ok_templates/element_particle_cap_alert.png`，左下角 UID/延迟已遮挡，模板导出到
  `assets/templates/`），再对按钮区做一次 OCR 并在本地分拣 `取消`/`确认` 标签，确认两个按钮
  唯一、同一行且位于正文下方；仅点击左侧 `取消`，绝不点击 `确认`。语义依据：`确认` 表示
  “仍要领取”，会提交领取结算；`取消` 只放弃本次领取，不消耗任何货币/道具。模板或 OCR 任一
  不满足、按钮不存在/不唯一或同一弹窗尝试达到 3 次上限时一律不点击（Fail-Closed），不会回退
  点击其他算子；尝试计数只在连续 3 帧未命中弹窗模板或到达目标页后重置。
- `claim_home` 在点击家园领取徽标后若出现该警告框，调用 `_handle_element_particle_cap_overlay`
  确认取消，并把当前 `pending` 槽位记入 `completed`（放弃已满槽位、保留另一槽位领取机会），
  不再把弹窗帧累计为未知帧或卡到 20 秒超时。
- `UIMixin.ui_goto` 的未知页错误与超时诊断追加 `overlay_hit`/`overlay_reason` 两个脱敏字段
  （最近命中的弹窗算子与原因，如 `element_particle_cap_template`/`missing_cancel_label`、
  `attempt_limit`），到达目标页后清空弹窗重试计数与诊断；回归测试覆盖真实截图正例、
  全部现有整图反例、同按钮无警告正文与有正文缺按钮的反例，以及 `claim_home` 弹窗取消与拒绝
  反例。
- `SeedShop._switch_home` 对确认点击统一按 1 秒节流（被拒绝时不再逐帧重点）并在失败
  日志中区分未到主界面/未发送 H/提示未确认；`claim_home` 超时保留原 `TimeoutError` 并补充
  帧统计日志。新增 `tests/test_ui_resilience.py` 覆盖以上路径。
