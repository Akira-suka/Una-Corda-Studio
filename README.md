<a href="assets/brand.svg"><img src="assets/icon.png" alt="Una Corda" width="64" height="64" align="right"></a>

# Una Corda Studio

面向 Windows 的单轨钢琴工作站。连接 MIDI 键盘即可练习，录下的演奏可以在钢琴卷帘中修改，再离线渲染成音频。

## 先从源码运行

使用 Windows x64、64 位 Python 3.11（安装时包含 Tcl/Tk）、支持 C++17 的 MinGW-w64 g++，以及本地的 Steinberg ASIO SDK。请将 g++ 放入 PATH，确保 SDK 根目录或其 common 子目录包含 asio.h 和 iasiodrv.h。即使用 WASAPI 播放，当前构建仍需要 ASIO 头文件。

另从 [Steinberg 官方 VST3 C API 仓库](https://github.com/steinbergmedia/vst3_c_api) 获取 `vst3_c_api.h`，放到 `native/steinberg/vst3_c_api.h`。该头文件只在本机编译时使用，Git 与打包工具均会忽略它。

在项目根目录打开 PowerShell，将下方 SDK 示例路径换成本机路径。

```powershell
py -3.11 -m venv .venv
$env:Path = "$PWD\.venv\Scripts;$env:Path"
python -m pip install -r requirements.txt
$env:ASIO_SDK_ROOT = 'C:\SDKs\ASIO'
.\build.ps1
python -X utf8 piano_ui.py
```

也可以在同一环境中运行 `run-dev.cmd`。首次使用可先打开 MIDI 文件试用编辑器。要听到声音，请在音色设置里载入自己的 SF2，或选择本机已安装并授权的 Synchron Pianos 插件和音色。开始录音前先选好 MIDI 输入和音频输出。

## 工作流与代码

| 环节 | 主要实现 |
| --- | --- |
| 监听与录音 | `native/live.cpp` 处理音频回调、MIDI 时间戳与踏板状态，`native/wasapi.cpp` 提供 WASAPI 输出 |
| 音源 | `native/synth.cpp`、`native/vst3_host.cpp` 处理 SF2 和插件，`audio_service.py` 管理音频进程 |
| 演奏界面 | `waterfall.py` 与 `gpu_render.py` 绘制音符，Direct2D 不可用时可回退到 CPU |
| 编辑与导出 | `mididoc.py` 维护 MIDI 事件和时序，`offline.py` 负责离线渲染 |

## 构建检查

```powershell
.\build.ps1 -Check
```

检查包含原生回调测试和 Python 测试。GUI 用例需要可用的 Windows 桌面。音频测试会生成临时合成音色。真实声卡延迟、驱动稳定性和商业插件兼容性仍需在目标硬件上实测。

播放、暂停、按钮背景和琴键侧板由 Tk 在本地绘制，外观会与便携版略有差异。

## 依赖和素材

- 仓库只提供源码、界面素材与测试。录音、个人配置、第三方插件、采样库、预设、ASIO SDK 和预编译二进制文件均需自行准备或生成。
- [miniaudio](native/miniaudio.h) 与 [TinySoundFont](native/tsf.h) 的许可信息随头文件保留。VST3 C API 请参阅 [Steinberg 许可说明](native/steinberg/LICENSE.txt)。
- 读取压缩预设名称的可选功能会查找 `native/zstd/zstd.dll`。使用时请提供兼容的 x64 zstd，参见 [zstd 许可说明](native/zstd/LICENSE.txt)。此文件缺失时仍可通过文件路径加载预设。
- 打包工具 `python tools/package_portable.py` 使用本地 Python 3.11 和 NumPy 生成便携包。分发前请核对本机依赖的许可。
