# brew-age-gate

给 macOS 上的 Homebrew 加一道默认 **72 小时**的冷却检查。安装、升级或重装前，脚本会核对 Formula、Cask 和依赖的定义文件最近何时变更。无法确认年龄时，暂缓相关包。

冷却期从 Homebrew 定义变更时间算起。它可能和上游软件发布时间不同，也可能延迟紧急安全更新。

## 先试用

需要 Homebrew、Git 和可用的 `/usr/bin/python3`。在仓库根目录执行以下命令。

```sh
./brew-age-gate --gate-doctor
./brew-age-gate install --dry-run jq
```

第一条命令只读检查配置。第二条会读取 Homebrew 元数据，可能查询 GitHub 并写入本地缓存，不会安装 jq。默认缓存目录为 `~/Documents/personal_configs/brew_config/cache/`。

## 接入交互式 zsh

将以下函数添加到 `~/.zshrc`，把路径替换成实际脚本位置。新开终端后用 `type brew` 确认函数生效。

```zsh
brew() {
  "$HOME/path/to/brew-age-gate/brew-age-gate" "$@"
}
```

非交互脚本和 CI 需要显式调用包装器。直接调用原生 Homebrew 不会触发检查。第三方 tap 的 Ruby 代码可能在读取元数据时执行。

## 查看执行结果

批量升级可能只执行获准的部分。退出码 42 也可能表示已有部分包升级成功。遇到未验证或回滚失败的结果时，先检查日志和实际安装状态。

```sh
./brew-age-gate --gate-journal --json
```

[完整说明](config/README.md) 包含命令范围、时间来源、缓存、退出码和回滚条件。

## 运行隔离测试

```sh
/usr/bin/python3 -B config/tests/test_brew_age_gate.py
```

测试使用临时目录和模拟的 Homebrew。
