# KH80 电平表读到 −∞ 的原因、MA1 的处理与使用建议

> 补充技术说明，基于对 KH80 固件 1.3.8 与 Neumann MA 1（NativeAOT）程序的静态逆向分析，以及实际使用中的现象整理。

## 一、现象

在使用 Neumann Controller（或其它直接读取 SSC `/m/audio` 的工具）时，KH80 的输入电平读数可能突然变成 `-inf`，界面显示“电平表无响应，重启音箱可恢复”。此时通常表现为：

- 音箱声音输出正常；
- 自动待机、低电平唤醒仍然正常；
- 重新连接、重新读取配置、切换普通设置不能恢复；
- 只有让音箱重新初始化（断电重启，或执行设备复位）才能恢复。

## 二、结论摘要

1. **`-inf` 是固件内部电平计算链路算出来并上报的值，不是本程序解析错误，也不是简单的显示问题。**
2. **电平表链路和自动待机/信号检测链路是两套独立路径。** 所以会出现“电平表卡死 `-inf`，但唤醒和出声正常”的现象。
3. **普通 SSC 读写无法把已经进入 `-inf` 的电平表刷新回来。** 固件没有暴露“重启电平表/重启 monitoring_ctl/复位 DSP 计量块”的普通接口，必须做一次 reset 级别的重新初始化。
4. **MA1 采用的是自动设备复位：** 对 KH80 走 `/device/factory_reset`（参数 `true`），其它 DSP 型机型走 `/device/restore FACTORY_DEFAULTS`。
5. **本程序不自动执行同样的 factory reset。** 这类操作可能是工厂级复位，可能清除或改动固件内部未知的隐藏参数，而我们只能确认并备份用户级 SSC 配置，无法保证完整恢复。因此本程序选择保留红色提示，请用户手工断电重启音箱。
6. **推荐规避方法：** 需要使用电平表查看音频设备输出电平或做校准前，**先保证音箱有持续的输入信号，再重启音箱**，并在启动过程中保持输入信号连续；这样可避免音箱在无输入状态下初始化后电平表突然进入 `-inf`。

## 三、固件侧分析（KH80 1.3.8）

分析对象为 `KH80-1_3_8.bin`（ARM Thumb-2 / eCos 固件，无完整符号表）。

### 1. 电平表上报链路

固件中与电平表有关的路径可以概括为：

```text
DSP 电平计量寄存器（I2C 读取 0x68 / 0x69）
        ↓
audio_drv_GetAudioInputLevel()
        ↓  Q23 定点 → double → log10 → dB / 校准
monitoring_ctl / MONITOR_AUDIO_INPUT / ev_audioInputLevel
        ↓
SSC /m/audio
```

固件中可以看到：

- `audio_drv_GetAudioInputLevel()` 的 trace 与错误处理分支；
- 从 DSP 读取两组 32 位定点值，按 Q23（乘以 2^-23）换算后参与 `log10` 计算；
- 计算过程中带有 `-4.3`、`27.35` 等校准常数，以及 `SetLevelmeterCorrection` 相关修正；
- `monitoring_ctl`、`MONITOR_AUDIO_INPUT`、`ev_audioInputLevel` 等模块/属性；
- `sys_param_set_input_levelmeter: invalid value` 的非法值保护。

因为最终 dB 值经过 `log10` 运算，**只要参与计算的 DSP 计量值为 0 或参考值无效，结果就会自然成为 IEEE 浮点的 `-inf`**。固件里虽然有非法值检查和读取失败的错误分支，但没有在发布 `-inf` 后自动重新初始化 DSP 计量块的逻辑。

### 2. 待机与唤醒链路

固件中另有独立的一条链：

```text
DSP_Drv signal detect（固定阈值 −91.0 dBFS）
Get/Set SampleAndHold（DSP 0x96 寄存器）
AUDIO_AVAILABLE / ev_audioAvailable
        ↓
StandbyController
```

相关字符串和模块包括：

- `DSP_Drv: signal detect gain: %f dB`
- `DSP_Drv: signal detect level: -91.0 dBFS`
- `Get SampleAndHold: 0x%x` / `Set SampleAndHold: 0x%x`
- `AUDIO_AVAILABLE`、`ev_audioAvailable`
- `StandbyController`、`standby isAudioAvailable: %d`

这条链负责检测“有没有音频信号”，用于自动待机和唤醒；它与 `/m/audio` 电平表上报链不是同一套数据源。因此电平计量/上报链卡死时，信号检测仍可以工作，自动待机唤醒和声音输出仍正常。

### 3. 为什么普通 SSC 方法恢复不了

- `/m/audio` 是只读的监测结果发布口；
- 固件内部属性 `MONITOR_AUDIO_INPUT` 由 `monitoring_ctl` / `audio_drv_GetAudioInputLevel()` 维护，SSC 没有提供普通的“强制刷新电平表”或“重启电平计量模块”接口；
- 修改音量、静音、输出电平、待机开关等参数只会影响校准值或功能状态，不会重新初始化已卡死的 DSP 计量/上报状态；
- 单纯进入/退出待机也不会重置这条电平计量链。

所以一旦进入 `-inf` 卡死状态，**必须执行 reset 级别的重新初始化** 才能恢复；物理断电重启是最直接、最安全的方式。

## 四、MA1 是怎么处理的

分析对象为 `MA 1 - Automatic Monitor Alignment.exe`（.NET 10 NativeAOT x64，无 IL，只能按原生代码与 NativeAOT 元数据/字符串分析）。

### 1. MA1 测试前的电平表与音箱电平表是同一路

MA1 在 **Output Signal Level Adaptation / 输出信号电平适配** 阶段会显示“Signal Level in dBu @{0} dBFS / 信号电平（dBu）@{0} dBFS”，用于确定输出信号链路的电平。

对应代码中可以看到：

- `ReadAllSignalLevelsOfSpeakers`
- `GetSignalLevelOfSpeakers`
- `GetSignalLevelInDbu`
- 读取路径按机型区分：
  - KH80 分支：读取音箱 SSC 的 `/m/audio`；
  - 其他 DSP 机型：读取 `/m/in/level` 或 `/m/in/aes67level`。

也就是说，**MA1 测试前的这个电平表读取的就是音箱自身的输入电平，和本程序读取的 `/m/audio` 同源**，并不是 MA1 独立测量的另一个电平。

另外，MA1 还存在**测量麦克风/音频接口输入电平**（例如 `VeryLowInputSignal` 等提示），那是 MA1 麦克风前级/采集链路的电平，与音箱内部输入电平表不是一回事。

### 2. MA1 对 KH80 `-inf` 的专门处理

MA1 中存在明确的异常类型和处理逻辑：

- `Kh80InputLevelMinusInfinityException`
- `HandleKh80InputLevelMinusInfinityException`
- `GetKh80ResetTaskAndDevices`

对应的本地化弹窗内容为：

- 标题：`Output Signal Level Adaptation Error / 输出信号电平适配错误`
- 正文：

  > The affected loudspeakers will be automatically reset. You can continue the process as soon as they are available again.
  >
  > If the error persists, please reboot the loudspeakers manually.
  >
  > 受影响的扬声器将自动重置。它们恢复可用后，你即可继续该过程。如果错误仍然存在，请手动重启扬声器。

MA1 中定位到的复位实现根据设备字段选择端点：

- 设备字段 `[+0x20]+0x44` 为 0：发送 `/device/factory_reset`，参数 `true`；
- 字段非 0：发送 `/device/restore`，参数 `FACTORY_DEFAULTS`。

KH80 读取 `/m/audio` 时该字段为 0，因此 **KH80 对应的自动重置路径是 `/device/factory_reset true`**。MA1 把它作为校准流程中的自动恢复手段，复位后重新等待设备可用并继续流程。

## 五、为什么本程序不自动执行 factory reset

虽然 MA1 会自动复位受影响的 KH80，但本程序**不照搬这个处置**，原因是：

- `/device/factory_reset` 从命名和行为上看可能是**工厂级复位**，不只是简单重启；
- 它可能清除用户设置，也可能触及固件内部的隐藏参数、校准数据或其它我们无法通过常规 SSC 接口完整读取和恢复的状态；
- 目前我们只能可靠读取/备份用户级配置，无法确认“复位后写回设置”能恢复到复位前的完整状态；
- 一旦隐藏参数或校准状态被改动，普通用户级操作可能无法恢复，风险高于手工断电重启。

因此，本程序不会自动发送 `/device/factory_reset`、`/device/restore` 或 `/device/update/startover` 等复位/流程控制命令。检测到 `-inf` 时，只显示红色提示和问号说明按钮，**请用户手工断电重启音箱**。这也是更保守、更安全的处理方式。

## 六、推荐的使用与规避方法

如果用户需要使用本程序的电平表查看音频设备的输出电平，或者用音箱做校准、电平适配等操作，建议按下面的流程操作：

1. **先准备并开启输入信号**：先把音频链路接好，让音频设备/声卡/REW 等向音箱输入一个持续信号（例如测试音、粉红噪声或已知电平信号），确认音箱当前有输入。
2. **在输入持续存在的情况下重启音箱**：保持上述输入信号不要中断，然后对音箱断电再上电（或重新启动音箱）。
3. **保持输入直到启动完成**：让输入信号持续经过音箱启动和初始化过程，等音箱重新上线、电平表读数稳定后，再使用电平表查看输出电平或开始校准。
4. **不要先无输入重启、再补加信号**：如果音箱在完全没有输入的状态下启动，初始化后再接入信号，更容易出现电平表突然变成 `-inf` 的情况。

也就是说：**为了避免这个问题，在准备使用音箱的电平表或做校准之前，应先保证音箱有输入，然后再重启音箱；保持持续输入，音箱就不会突然变成 `-inf`。** 这是当前实测下可行且推荐的操作方法。

如果电平表已经变成 `-inf`：

- 先确认输入信号已经接好并持续播放；
- 再对音箱执行断电重启；
- 等设备重新连接后重新读取电平；
- 若仍然异常，可在保持输入的情况下再重复一次断电重启流程。

## 七、说明与局限

- 本说明基于对 KH80 固件 1.3.8 和 MA 1 程序的静态逆向前提整理；固件没有完整符号表，MA1 为 NativeAOT 程序，因此无法像普通源码一样完全还原调用链。
- 固件侧能确认 `-inf` 来自内部电平计算/上报链，且与待机信号检测链分离；但“具体哪个事件触发 DSP 计量值变 0/无效”无法在无在线调试的情况下 100% 锁定到单条指令。
- MA1 的自动复位调用链只能通过代码结构、异常类名、弹窗文案和设备字段分支推断，不能 100% 符号化确认，但这是其唯一的设备复位实现。
- “先保证有输入，再重启音箱”来自实际使用经验，属于推荐的规避方法；并不改变固件本身的缺陷。
- 分析过程未修改程序代码，也未向音箱发送任何 factory reset、restore 或升级控制命令。
- 当前仅针对 KH80 固件 1.3.8 进行验证，其它型号尚未逐一验证。
