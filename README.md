# Neumann Controller

Neumann Controller 是一款基于森海塞尔 SSC 协议的 Windows 桌面控制工具，支持读取并调整监听音箱的输出电平、延时、相位、10 段 EQ、Logo 亮度，并提供实时输入电平与音箱温度显示、EQ 方案导入导出以及 REW 测量软件联动。只需下载 `setup.exe`，安装即可使用。目前仅测试了 KH80，其他型号尚待验证。作者：银盐卤化540。

## 下载与安装

- 下载 [setup.exe](setup.exe) 并双击运行，按提示安装即可。
- 支持 Windows 10 64 位及以上系统。
- 安装包已内置完整运行环境，无需另外安装 Python、.NET 等框架。
- 安装后可生成桌面快捷方式与开始菜单项，可在“应用和功能”中卸载。

## 功能

- 自动发现同一网络中的 SSC 音箱（mDNS / DNS-SD，TCP 45）
- 实时输入电平显示（dBFS、有效值电压、dBu、dBV）与音箱温度显示（每 1 秒读取一次）
- 自动待机时间与触发电平调节（步进 1，支持长按连续调节；触发电平位置显示在电平表上，自动待机关闭时置灰）
- 输出电平、延时、相位校正、输入反相、10 段参量 EQ
- Logo 亮度调节（即时生效）、闪灯识别、左右交换
- 读取配置、还原默认值、写入并回读校验
- 写入前自动备份当前快照到程序目录 `backups/`

### EQ 方案导入 / 导出

- 每只音箱面板提供“导出 EQ / 导入 EQ”按钮，可把当前界面的 10 段 PEQ 保存为 TXT 方案，或从 TXT 方案导入。
- 方案文件为纯文本，`#` 开头为注释行，包含 10 组 PEQ 参数（Band / Enabled / Frequency / Q / Gain）。
- 导入只修改界面参数，不会写入音箱；需点击“写入此音箱 / 写入全部音箱”才会写入设备。
- 导入或导出后会在按钮旁显示方案文件名。

### REW 5.40 联动

- 顶部任务栏提供“使用REW测量”按钮：
  - 自动查找本机安装的 REW；需要 **REW 5.40 或更新版本**（REW API 从 5.40 开始提供）。
  - 自动把 REW 的 EQ 设备设为通用 `Configurable PEQ`，并把限值配置为 KH80 参数：10 段、48 kHz、10–24000 Hz、Q 0.1–16、增益 -20–+12 dB、Classic Q。
  - 以 `-api` 参数启动 REW，等待本地 API `127.0.0.1:4735` 就绪，并尝试把默认 EQ 设备及当前选中测量切换为 `Configurable PEQ`。
  - 如果未安装 REW 或版本低于 5.40，会提示下载 REW 5.40 版本：<https://www.avnirvana.com/threads/rew-api-beta-releases.12981/>
- 每只音箱面板提供“从REW获取EQ”按钮：
  - 通过 REW API 读取 REW 当前选中测量的 EQ 滤波器参数。
  - 若当前测量使用的不是 Configurable PEQ，会自动切换为 Configurable PEQ 后再读取。
  - 只更新 Neumann Controller 界面参数，不写入音箱；来自 REW 的启用段显示为绿色。
  - 未使用或关闭的段自动设置为不启用，并恢复为 1000 Hz、Q=1、增益 0 dB。
  - 导入后仍需手动点击“写入此音箱 / 写入全部音箱”才会写入设备。

## 说明

- 当前仅测试了 KH80；其他预存型号的数据仅供参考，尚未逐一验证。
- 若电平表读数锁死在 −∞，请先确保音箱有输入信号，再断电重启音箱；详细原因、MA1 的处理方式和规避方法见 [LEVEL_METER_NEG_INF.md](LEVEL_METER_NEG_INF.md)。
- 音箱可读取/可操作参数的详细中文说明见 [KH80_SSC_FUNCTIONS_ZH.md](KH80_SSC_FUNCTIONS_ZH.md)。
- 左右位置映射与备份文件保存在程序安装目录（`sides.json`、`backups/`）。
- 使用 REW 联动功能前请确认安装的是支持 API 的 REW 5.40 或更新版本；旧版 REW 启动 `-api` 会提示 `API not supported in this build`。

## 作者

银盐卤化540

## 开源

本项目为公开项目，所有人均可下载使用。
