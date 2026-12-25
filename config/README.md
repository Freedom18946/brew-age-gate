# Homebrew 72h Age Gate

这份文档记录本机 Homebrew 供应链冷却策略，方便以后调整或排查。

## 2026-12-24 审计修复

- 默认冷却期保持 72 小时。点名安装和 exec 的所有目标都检查，包括已安装、显示未过期的 Cask。exec 要求规范 Formula 名称。没有参数的 upgrade 先验证完整清单，排除 pinned，按 Formula 和 Cask 分组执行获准的具体名称。空清单不启动 upgrade。
- 预检覆盖 macOS 27、安装记录中的构建选项、可选依赖和有版本条件的系统依赖。已安装 HEAD、无法确定身份或无法保证协同升级时停止相应分支。日期跨年本身不构成 ABI 主版本变化。
- 每步重新检查 API 内层索引、工作树定义与补丁。写后核对版本、revision、tap、receipt 和链接。通过 receipt 或已知 Cellar 重命名链接核对 opt 别名。首次使用将重新查询旧版 metadata 缓存，不需要手工清理。
- 默认对写入的 Formula 和已知反向依赖做链接检查。工具失败、非零输出无法归因、检查超时、结果缺失时标记未验证，停止自动恢复。自动回滚仅限一个可归因的库、一个已知旧 keg 和一个已批准新 keg。先记恢复路径，再在同一文件系统内隔离，重链不使用 `--overwrite`。失败时按日志核对现场，严禁直接重试整条命令。
- 执行前重排共用同一时间预算。执行后验证与恢复各自使用独立的 `BREW_AGE_GATE_VERIFY_MAX_SECONDS` 时间窗。0 表示该阶段无总上限。包装器的 update 与写计划共用会话锁。原生 brew 进程不受该锁控制。
- 运行 `brew-age-gate --gate-journal --json` 查看检查结果。历史的未验证记录保留。部分执行的拒绝原因见 `policy_reasons`，恢复步骤及隔离目录见 `recovery`。exec 的用户程序参数不写入包装器日志和重试提示。
- 当前版本的复测命令见文末。

## 2026-12-12 上线更新

- **72 小时冷却证据**按包类型、tap、规范名称、定义路径和校验和核对，本地补丁也纳入校验。跨 tap HEAD 仅在本地 Git 历史能证明相关文件从未变更时复用年龄证据。
- **构建依赖与 ABI**按当前 macOS 和架构判断是否会使用 Bottle。无法确认时递归检查构建依赖，并对可能隐式升级的已安装构建依赖做 ABI 检查。需要协调升级的显式目标按包去重。
- **执行验证与回滚**每步检查 Formula 的 Cellar 和链接，以及 Cask 的 Caskroom。发现计划外变更或无法确认实际状态时，停止后续步骤和自动回滚。确认变更范围后，才对新增链接故障尝试回滚并复验。
- **诊断和超时**用 `brew-age-gate --gate-doctor` 检查配置，用 `brew-age-gate --gate-journal` 查看执行、验证和回滚结果。两条命令均为只读并支持 `--json`。执行前检查与执行后的链接验证各有独立预算。

## 改动了什么

新增脚本：

- `~/Documents/personal_configs/brew_config/brew-age-gate`（解释器固定为 `/usr/bin/python3`，`~/.local/bin/brew-age-gate` 软链接至此）

修改 shell 配置：

- `~/.zshrc`
- 在 PATH 配置之后加入 `brew()` 函数，让交互式 zsh 中的 `brew` 先经过 `brew-age-gate`
- 默认设置 `BREW_AGE_GATE_HOURS=72`

缓存文件：

- `~/Documents/personal_configs/brew_config/cache/versioned-commit-cache.json`（保留 `~/.cache/brew-age-gate` 兼容软链接）
- 按包身份与内容校验和索引的 commit 时间缓存，跨 `brew update` 时验证来源历史（见 [缓存与持久化](#缓存与持久化)）
- `~/Documents/personal_configs/brew_config/cache/first-seen-cache.json`
- 用于可选的 first-seen 模式，记录本机第一次看到某个 package/version/source checksum 的时间
- `~/Documents/personal_configs/brew_config/cache/info-cache.json`：带有效期和本机状态指纹的 Homebrew metadata 缓存
- `*.lock`：写缓存时的文件锁，可忽略

## 生效范围

会检查这些命令：

- `brew install ...`（包括内置别名 `brew instal`）
- `brew upgrade ...`
- `brew reinstall ...`
- `brew exec --formulae=a,b ...`（别名 `brew x`）：按 install 规则检查 `--formulae` 列出的包

直接拒绝（需要 `BREW_AGE_GATE_BYPASS=1`）：

- `brew bundle` / `brew bundle install`，以及带 `--install` 的 `bundle exec/sh/env`：会批量安装 Brewfile 里的包，无法逐个检查
- `brew exec` / `brew x` 不带 `--formulae=`：Homebrew 会自己推断并安装提供该命令的 formula
- `brew as-brew-user` 和 `brew as-console-user` 无法绑定目标账户及安装前缀。
- 本机 Homebrew 不支持安全的 `reinstall --dry-run`，包装器拒绝该组合。
- `brew version-install`：从历史中提取旧版本定义再安装，无法判断冷却时间

不会拦截这些命令：

- `brew info` / `search` / `list` / `outdated` / `update`
- `brew bundle check/list/dump/edit/add/remove/cleanup`（不带 `--install`）
- 其他不涉及安装/升级/重装的命令，以及任何 `--help`

交互式 zsh 中的 `brew` 和显式调用的 `brew-age-gate` 都会经过护栏。非交互脚本中的裸 `brew` 或对 `/opt/homebrew/bin/brew` 的直接调用会直连 Homebrew。

## 工作原理

Homebrew JSON metadata 里没有直接提供“某个版本上架时间”。因此脚本使用一个本地可验证的近似值：

1. 调用真正的 Homebrew：`/opt/homebrew/bin/brew info --json=v2 <package>`
2. 从 JSON 里读取：
   - formula/cask 类型
   - tap 名称，例如 `homebrew/core`、`homebrew/cask`、`steipete/tap`
   - Ruby 定义文件路径，例如 `Formula/j/jq.rb`
   - 当前 tap commit head
3. 查这个定义文件在 tap 仓库里的最近一次 commit 时间：
   - 本地 tap 已 clone 时优先用 `git log`
   - 官方 API-only tap 或本地历史不可用时，用 GitHub commits API 查询（最多 8 个并发）
4. 本地 clone 的 tap（所有第三方 tap）额外取定义文件的 mtime 作为下限，见 [防 commit 时间伪造](#防-commit-时间伪造)
5. 如果最近变更时间距现在不足 `BREW_AGE_GATE_HOURS`，就拒绝执行
6. 依赖了被拒绝包的包也一起拒绝，见 [依赖检查](#依赖检查)
7. 检查通过后，脚本设置 `HOMEBREW_NO_AUTO_UPDATE=1` 和 `HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1`，再执行真正的 Homebrew。GitHub 凭据处理见下文，其他环境变量继续传递。

这个策略的含义是：本机只允许安装/升级“Homebrew 定义文件已经稳定存在至少 72 小时”的包。

## 防 commit 时间伪造

git 的 committer date 由提交者自己填写。第三方 tap 作者（或入侵了该 tap 的人）可以用 `GIT_COMMITTER_DATE=2020-01-01 git commit` 把新提交伪装成很早以前的提交，单看 commit 时间就能直接绕过冷却。

第三方 tap 一定是本地 git clone。`brew update` 拉到新提交时，git 会重写变更过的定义文件，文件 mtime 就是它真正到达本机的时间，提交者无法控制。所以对本地 tap：

```text
有效时间 = max(commit 时间, 定义文件 mtime)
```

只有当文件内容的 sha256 与 Homebrew 报告的 `ruby_source_checksum` 一致时才采用 mtime。官方 tap 使用 API 时跳过不匹配的旧 clone 文件，强制本地来源时必须逐文件验证；第三方 tap 不匹配或无法验证时拒绝，避免实际安装定义与被检查定义不一致。

官方 `homebrew/core`、`homebrew/cask` 在 API 模式下没有本地文件，commit 由 BrewTestBot 生成，仍然信任 GitHub 上的 commit 时间。

副作用：重新 `brew tap` 一个 tap（或整个 tap 目录被重新 clone）后，该 tap 所有定义文件的 mtime 都会变成当前时间，需要等一个冷却周期。

## 七项功能与实际边界

1. **兼容、冲突与 ABI 双层防护（方案 A + 方案 C）**：
   - **声明冲突检查**：按 Homebrew `conflicts_with` 声明检查计划安装的包及已安装包，双向阻断互斥软件。
   - **方案 A（事前：ABI 感知的反向依赖闭包）**：默认开启（`BREW_AGE_GATE_ABI_GUARD=1`）。通过 Homebrew receipt 里的 `compatibility_version`（SOVERSION）、主版本或 `0.x` 次版本跃迁、以及消费方 revision rebuild 特征，事前预测破坏性 ABI 变更。向上扩展受影响的已安装 dependents：
     - 若消费方被 `pinned` 或无可用升级，直接阻断底层库升级；
     - 若消费方未满 72 小时，通过反向阻断规则连带暂缓底层库（避免出现应用断链）；
     - 若消费方已满 72 小时，将其纳入协同升级计划，并按规范包名去重。
   - **方案 C（事后链接检查与回滚）**默认开启（`BREW_AGE_GATE_LINKAGE_ROLLBACK=1`）。升级时保留旧 keg，升级后用 `brew linkage --test` 检查受影响的库及其消费方。只有在变更范围已核实、可识别新增链接故障时才尝试回滚。
   - **历史 linkage 检查**：仍可设 `BREW_AGE_GATE_CHECK_LINKAGE=1`，在安装前对已安装包做静态坏链排查。
2. **环境变量透传**：受保护命令默认关闭自动更新和未检查的 dependents 自动升级，并移除传给执行进程的 GitHub token。
3. **Metadata 缓存**：带状态指纹和 TTL 的 `brew info` 缓存，加锁合并、独立临时文件、原子替换；损坏时回退查询。
4. **依赖树分析**：按 BFS 层批量加载，支持 formula/cask、运行时依赖、推荐依赖及源码构建依赖。任何被拦依赖都会阻断上层包，循环依赖不会死循环。
5. **分层拦截**：命令边界、metadata、声明冲突、年龄检查、依赖阻断传播依次处理，最后才执行 Homebrew。`exec` 子命令传给用户程序的 `--help` 不会跳过 gate。
6. **更新后预热**：真实 `brew update` 成功后，预热过期包及其依赖的 metadata 和年龄证明。放在更新之后，避免缓存旧索引；默认预算 30 秒。预热失败不会把成功的 update 改成失败。
7. **故障处理与人工绕过**：网络失败按 repo 熔断；超时仍保存已完成查询；未知包及其依赖者继续拦截。可以继续处理独立且已通过检查的包，普通包命令可显示单次 bypass 提示，不会自动绕过。

ABI 保护与自动回滚配置（方案 A + 方案 C）：

```bash
BREW_AGE_GATE_ABI_GUARD=1              # 0 = 关闭方案 A 的 ABI 闭包扩展与反向依赖阻断
BREW_AGE_GATE_LINKAGE_ROLLBACK=1       # 0 = 关闭方案 C 的事后 Linkage 验尸与自动回滚
BREW_AGE_GATE_ROLLBACK_DIR=~/Documents/personal_configs/brew_config/cache/rollback-kegs  # 隔离损坏新 keg 的目录
```

- **方案 A 机制（事前拦截与协同升级）**：在升级底层共享库时，扫描反向依赖。若检测到 SOVERSION (`compatibility_version`) 变动、主版本跳变或消费方 revision rebuild，自动安排符合冷却条件的下游依赖协同升级。消费方仍在冷却期或已被固定版本时，阻断底层库升级。
- **方案 C 机制（事后链接检查与回滚）**：升级时注入 `HOMEBREW_NO_INSTALL_CLEANUP=1` 保留旧 keg。通过链接检查确认升级引入故障且实际变更符合计划后，尝试将新 keg 隔离到 `BREW_AGE_GATE_ROLLBACK_DIR`，恢复并验证旧 keg 的链接状态。

预热配置：

```bash
BREW_AGE_GATE_PREWARM=1               # 0 = 关闭更新后的预热
BREW_AGE_GATE_PREWARM_MAX_SECONDS=30  # 0 = 跳过预热
```

策略拦截或仅执行并验证了合规子集时返回 **42**。执行结果无法验证时返回 **43**，回滚通过复验时返回 **44**。这两种情况下，Homebrew 的非零退出码优先。回滚失败且需要人工处理时返回 **45**。

## 时间来源模式

默认模式：

```bash
BREW_AGE_GATE_SOURCE=commit
```

该模式使用 Homebrew 定义文件的最近 commit 时间，并为本地 tap 加上 mtime 下限。没有本地 `homebrew/core` checkout 时，需要 GitHub commits API 提供证据。同一个 tap HEAD 下可复用有效缓存（见 [缓存与持久化](#缓存与持久化)）。

完全不走 GitHub API 的模式：

```bash
BREW_AGE_GATE_SOURCE=first-seen brew upgrade
```

first-seen 模式只使用 Homebrew JSON metadata 和本地缓存。脚本第一次看到某个 `formula/cask + version + ruby_source_checksum` 时写入 `~/Documents/personal_configs/brew_config/cache/first-seen-cache.json`；只有本机已经看到超过 `BREW_AGE_GATE_HOURS` 后才允许安装/升级。

这个模式是保守近似：它不能证明真实发布时间，但能保证“本机不是刚刚第一次看到这个定义”。刚启用时，很多实际已经很老的版本也会先被挡住一个冷却周期。

永久使用 first-seen 模式可在 `~/.zshrc` 的 Homebrew age gate 段落附近加入：

```bash
export BREW_AGE_GATE_SOURCE="${BREW_AGE_GATE_SOURCE:-first-seen}"
```

## 为什么通过后禁用 auto-update 和 dependents 检查

如果检查完包定义后，真正执行 `brew install/upgrade` 时 Homebrew 又自动 `brew update`，metadata 可能变成一个刚更新、未检查的新版本。所以通过检查后，脚本默认设置：

```bash
HOMEBREW_NO_AUTO_UPDATE=1
```

如需允许 Homebrew 在通过 gate 后仍自动更新，可临时使用：

```bash
BREW_AGE_GATE_ALLOW_AUTO_UPDATE=1 brew install <package>
```

通常不建议这样做。

Homebrew 升级某个包 A 之后，还会自动升级所有依赖 A、且已过期的包（dependents）。这些包没有被 gate 检查过，甚至可能正是刚被拦下的包。所以所有受保护的安装、升级、重装和显式 `exec` 命令都会设置：

```bash
HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1
```

Homebrew 会因此打印一条 “not checking for outdated dependents” 警告，这是预期行为。无参数 `brew upgrade` 也关闭这个旁路，避免自动修复时重装未检查的 dependent。代价是 linkage 损坏的 dependent 不会被顺带重装，需要通过 gate 显式重装，或在人工审查后绕过。

## 缓存与持久化

脚本维护三份缓存：

1. **versioned-commit-cache**（`versioned-commit-cache.json`）：按包类型、tap、规范名称、定义路径和校验和索引，有本地补丁时也纳入补丁指纹。跨 HEAD 复用须经本地 Git 证明旧 HEAD 是当前 HEAD 的祖先，且期间定义和补丁均未变更。缺源文件校验和时，缓存键包含版本和 tap HEAD。
2. **first-seen-cache**（`first-seen-cache.json`）：仅 first-seen 模式使用。
3. **info-cache**（`info-cache.json`）：缓存 `brew info --json=v2` 的结果。默认 300 秒；API 索引、tap HEAD/index、安装目录或链接状态改变时立即失效。缓存的本地定义文件 stat 改变时也会失效。不会直接信任过期 metadata。

mtime 下限不缓存，每次现算（只是一次 stat 和一次 sha256）。

版本化缓存自动过期：

```bash
BREW_AGE_GATE_CACHE_TTL_DAYS=30   # 记录保留天数，0 = 永不过期
BREW_AGE_GATE_VERSIONED_CACHE=~/Documents/personal_configs/brew_config/cache/versioned-commit-cache.json
```

过期记录在写入时自动清理。即使版本号没变，修改依赖定义、补丁或校验和也会触发重新核对。

写缓存时先加文件锁，再重读磁盘内容、合并本次新增记录，然后写临时文件并原子替换。多个 brew 同时运行也不会互相覆盖或写坏文件。缓存文件如果损坏，会打印 warning 并从空缓存开始。

旧版 `commit-cache.json` 和未接入的 `prewarm-cache.json` 不再使用；修复过程不自动删除已有文件。

Metadata 缓存配置：

```bash
BREW_AGE_GATE_INFO_TTL_SECONDS=300   # 0 = 禁用 metadata 缓存
BREW_AGE_GATE_INFO_CACHE=~/Documents/personal_configs/brew_config/cache/info-cache.json
```

缓存读取失败或写入失败只打印 warning。读取失败时重新查询；没有可靠年龄证明时仍拦截，不会因为缓存坏了而放行。

## GitHub 认证

未认证时 GitHub API 限流 60 req/h，批量检查容易撞限流。脚本只在第一次真正需要调用 GitHub API 时取 token：

- 当前环境已有 `GITHUB_TOKEN` / `GH_TOKEN` 时直接使用
- 否则执行 `gh auth token`（已安装并登录 `gh` CLI 时）
- 都没有时保持未认证

从 gh 读取的 token 只用于 GitHub 请求。默认从受保护的执行、update、exec 子进程中移除调用者导出的 `GH_TOKEN` 和 `GITHUB_TOKEN`。确需传递时可对单次命令设置 `BREW_AGE_GATE_PASS_GITHUB_TOKENS=1`，用户程序也会收到凭据。非受保护透传和主动 bypass 保留原环境。token 过期或被撤销（HTTP 401）时，自动改用未认证请求重试。

认证后限流提升到 5000 req/h。复用有效的版本化缓存可减少网络查询。

登录 `gh`：

```bash
gh auth login
```

## 超时和快速失败

默认 commit 模式会设置总运行预算，避免局部 Homebrew metadata 查询或 GitHub API 查询拖住整个命令：

```bash
BREW_AGE_GATE_MAX_SECONDS=120
BREW_AGE_GATE_BREW_TIMEOUT=30
BREW_AGE_GATE_LOCAL_GIT_TIMEOUT=5
BREW_AGE_GATE_GITHUB_TIMEOUT=5
BREW_AGE_GATE_GITHUB_WORKERS=8    # 并发查询数，1 = 串行
```

执行后的链接验证使用 `BREW_AGE_GATE_VERIFY_MAX_SECONDS`（默认 60 秒）和 `BREW_AGE_GATE_VERIFY_MAX_ITEMS`（默认 0，不限数量）。预算用尽且验证仍未完成时，执行日志会标记未验证结果。

连接错误、超时、限流、认证重试失败和服务端错误会停止对此仓库的新查询。单个路径的 404 不影响其他路径。

所有数值变量必须是有限的非负数，否则直接拒绝执行。`BREW_AGE_GATE_GITHUB_WORKERS` 还必须是 1–32 的整数。总预算设为 0 表示不限制；单次超时设为 0 时仍受非零总预算约束。

临时放宽预算示例：

```bash
BREW_AGE_GATE_MAX_SECONDS=60 brew upgrade
```

## 调整冷却时间

临时改成 24 小时：

```bash
BREW_AGE_GATE_HOURS=24 brew install <package>
```

永久调整默认值，修改 `~/.zshrc` 里的这一行：

```bash
export BREW_AGE_GATE_HOURS="${BREW_AGE_GATE_HOURS:-72}"
```

例如改成 96 小时：

```bash
export BREW_AGE_GATE_HOURS="${BREW_AGE_GATE_HOURS:-96}"
```

改完后执行：

```bash
source ~/.zshrc
```

## 临时绕过

确认风险后，单次绕过：

```bash
BREW_AGE_GATE_BYPASS=1 brew install <package>
BREW_AGE_GATE_BYPASS=1 brew upgrade <package>
BREW_AGE_GATE_BYPASS=1 brew reinstall <package>
```

绕过时会直接执行真正的 Homebrew，不做 age gate。

## 禁用这个机制

临时禁用当前 shell 的函数：

```bash
unfunction brew
```

或直接调用真实 Homebrew：

```bash
/opt/homebrew/bin/brew install <package>
```

永久禁用：

1. 打开 `~/.zshrc`
2. 删除或注释 `Homebrew supply-chain age gate` 那一段
3. 重新打开终端或执行 `source ~/.zshrc`

## Fail-closed 行为

以下情况默认拒绝：

- `--HEAD`
- `--fetch-HEAD`
- 从 URL/path 直接安装，例如 `brew install ./package.rb`
- 无法确认 tap/source metadata
- 无法确认定义文件最近变更时间
- [生效范围](#生效范围) 中“直接拒绝”的命令

这些场景无法可靠判断“上架后冷却时间”，所以默认要求人工确认后使用 `BREW_AGE_GATE_BYPASS=1`。

## 依赖检查

默认会遍历运行时依赖和推荐依赖。依赖按 BFS 层批量加载（每层一次 `brew info` 调用），避免逐个依赖单独查询。

只有 Homebrew 真的会安装或升级的依赖（未安装，或已安装但过期）才做冷却检查。已安装且是最新的依赖不会被动到，所以跳过；但仍会继续遍历它的下层依赖。这样可以避免“定义文件被非版本改动碰了一下”（比如为新 macOS 重建 bottle）导致误拦。

任何一个依赖被拦截时，依赖它的包（沿依赖链向上）也一起被拦截，输出里会显示为：

```text
formula httpie: depends on blocked formula openssl@3
```

原因：Homebrew 安装这个包时会把缺失或过期的依赖一起装上，只从命令行里删掉被拦截的依赖名字没有用。这是保守策略：对已安装但过期的依赖，Homebrew 实际上不一定会升级它（取决于 bottle 要求的最低版本），所以偶尔会多拦。

命令行里用别名、旧名或带 tap 前缀的名字也能正确解析，例如 `brew install python`、`brew install homebrew/core/jq`。

无参数 `brew upgrade` 无论是否部分被拦，脚本对通过检查的子集分别执行 `brew upgrade --formula ...` 和 `brew upgrade --cask ...`。这样和 formula 同名的 cask（例如 `docker`）不会被误当成 formula。`-g` 在 `upgrade` 里等于 `--greedy`，会一并传给 `brew outdated`。

`BREW_AGE_GATE_CHECK_DEPS=0` 仅适用于没有 Formula 或 Cask 依赖的 Cask 安装或升级。关闭依赖检查后，护栏会拒绝执行涉及 Formula 或有包依赖的 Cask 的计划。

需要源码构建，或无法证明会使用匹配的 Bottle 时，护栏递归检查构建依赖。下面的命令强制源码构建。

```bash
brew install --build-from-source <package>
```

也可以显式开启 build dependency 检查：

```bash
BREW_AGE_GATE_INCLUDE_BUILD_DEPS=1 brew install <package>
```

## 已知限制

- 第三方 tap 的 Ruby 可能在读取 metadata 时执行。包装器不隔离 Ruby，也无法约束 Homebrew 内部的自举流程，例如特定配置下 update 安装证书或工具。
- 多步命令可能部分完成。验证覆盖可观测的 Homebrew 安装记录和链接，不覆盖应用自行更新、安装脚本的所有外部写入或其他进程在最后一次检查后发生的并发写入。
- 保守策略可能增加拦截。例如无法证明实际使用的 Bottle 时会检查构建依赖；检查工具无法给出明确结果时也会停止自动恢复。

- 仅凭 `brew info` 里的依赖声明无法提前 100% 穷尽所有未声明的动态加载行为；虽已通过方案 A（事前 ABI 闭包分析与协同升级）与方案 C（事后定向 linkage 验尸与旧 keg 自动回滚）形成双层防护，但对于非 Homebrew link 管理的私有插件或无 receipt 的自编译程序仍需注意。
- commit 时间不是 upstream release 时间，而是 Homebrew formula/cask 定义文件的最近变更时间。
- first-seen 时间不是 upstream release 时间，也不是 Homebrew 真实发布时间，只是本机第一次看到该 package/version/source checksum 的时间。
- 如果一个 formula 文件被非版本相关的小改动更新，也会重新开始冷却窗口（仅影响需要安装/升级的包）。
- 官方 tap 在 API 模式下仍然信任 GitHub 上的 commit 时间，没有本地 mtime 可以兜底。
- `sha256 :no_check` 的 cask（通常是 `version :latest`）定义文件不变，下载的二进制却随时在变，gate 对它们无效。对此类 Cask 以及缺少固定 SHA-256 的安装目标，脚本默认阻断并提示人工审核。
- 如果上游发布了紧急安全修复，72h 冷却可能延迟修复，需要人工评估后绕过。
- 这个 gate 只能降低“刚上架恶意/污染更新立刻安装”的风险，不能替代 checksum、签名、tap trust、备份和最小权限。
- 其他 shell、CI 和非交互脚本需要显式调用 `brew-age-gate` 才能使用护栏。

## 快速自测

确认 wrapper 生效：

```bash
type brew
```

应看到：

```text
brew is a shell function from ~/.zshrc
```

测试一个已安装且无需下载的包：

```bash
brew install -n jq
```

测试一个未满冷却时间的包时，应看到类似：

```text
brew-age-gate: blocked by policy:
```

确认当前环境是否导出了 GitHub token，不打印凭据值。

```bash
[[ -n "$GITHUB_TOKEN$GH_TOKEN" ]] && echo present || echo absent
```

确认版本化缓存已写入：

```bash
/usr/bin/python3 -c "import json;print(len(json.load(open('$HOME/Documents/personal_configs/brew_config/cache/versioned-commit-cache.json'))),'entries')"
```

## 修复记录与回归测试

2026-11-05 修复：恢复丢失的 commit 查询路径和语法；按七项功能在副本上逐项实现并测试，再原子替换主脚本。保持 72h 默认冷却和未知状态拒绝策略。

主脚本位置为 `~/Documents/personal_configs/brew_config/brew-age-gate`（`~/.local/bin/brew-age-gate` 软链接至此）；本目录 `brew-age-gate` 为指向它的相对软链接。

回归测试使用隔离缓存、临时文件及 fake Homebrew，不会安装或升级真实包：

```bash
/usr/bin/python3 ~/Documents/personal_configs/brew_config/config/tests/test_brew_age_gate.py
```
