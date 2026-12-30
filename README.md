# Topaz 星光独立UI — 使用说明

直接调用本机已安装的 Topaz Video 引擎（neuroserver / ffmpeg），不装 ComfyUI、不依赖浏览器，一个 exe 在桌面完成星光超分、插帧、链式处理以及自动二次放大。

- `Topaz星光UI.exe`：窗口版，双击即用
- `Topaz星光CLI.exe`：命令行版，供 AI / 脚本调用
- `topaz_ui.py`：全部源码（tkinter 界面 + 引擎调用）
- `slptune/`：调优与 Fast 3 VAE 混合注入组件（随 exe 内嵌）

引擎自动检测（手动配置 → 注册表 → 常见路径），模型库按盘符扫描 `ProgramData\Topaz Labs LLC\Topaz Video\models`；检测失败可在标题栏「引擎设置…」手动指定。

## 启动

### 窗口版

```bat
Topaz星光UI.exe               # 桌面窗口
python topaz_ui.py --check    # 引擎环境检测
python topaz_ui.py            # 源码运行（Python 3.10+，纯标准库）
```

### CLI 命令行（AI / 脚本推荐）

```
Topaz星光CLI.exe 视频1.mp4 视频2.mp4                     # 默认：超分x2 + 插帧60fps，输出在视频同目录
Topaz星光CLI.exe 某个目录                                # 目录自动收集全部视频
Topaz星光CLI.exe a.mp4 --mode upscale                    # 仅超分
Topaz星光CLI.exe a.mp4 --mode upscale --resolution 4k    # 目标 4K（按横/竖屏自动对齐平台画幅）
Topaz星光CLI.exe a.mp4 --scale 1.5 --fps-out 48 --model slm
Topaz星光CLI.exe --check                                 # 引擎环境检测
Topaz星光CLI.exe a.mp4 --json                            # 结果以 JSON 输出
```

常用选项：`--mode chain|upscale|fi`、`--scale` 或 `--resolution 1080p|2k|4k`（二选一）、`--fps-out 60`、`--fps-in`、`--model slp-26|slm|astra…`、`--fi-model aion-1|apo-8|…`、`--strength`、`--vram`、`--run-mode daily|full`、`--gpu auto|0|1`、`--tune auto|native|conservative`、`--fast-vae` 及 `--fast-vae-mode` / `--fast-vae-desoft` / `--fast-vae-desoft-sigma` / `--fast-vae-desoft-thresh` / `--vae-no-offload`、`--seg`、`--trim`、`--enc gpu|cpu`、`--out`、`--shutdown`、`--json`。

- 输出命名：`原名_标注.mp4`（如 `原名_星光2x_插帧60fps.mp4`），重名自动 `_2` 不覆盖
- 多文件逐个处理，单个失败继续；`--json` 时只输出最终 JSON
- 退出码：0=全部成功，3=有失败，2=参数/输入错误

## 操作流程

1. **输入视频**：粘贴路径回车或「选择视频…」加入列表；只有列表里待处理（无标记）的文件会被处理，按顺序逐个跑；可移除、上移、下移、清已完成、清空；启动时列表为空，已跑完的路径需重新加入（同路径会原地重置为待处理）
2. **模式**：星光超分 / 插帧 / 超分+插帧（链式）
3. **超分参数**：
   - 模型：星光 2.6、星光 Mini、Astra / Astra HQ / Astra Sharp / Astra Fast
   - 放大倍数 1.0~4.0；→1080p / →2K / →4K 按视频平台 16:9 画幅 contain 适配（短边 1080 / 1440 / 2160，横竖屏自动选择，不超框不拉伸）
   - 增强强度滑杆（0.7 柔和 / 1.0 默认 / 1.3 最猛）
   - **运行模式**：日常（总显存−3.0GiB 留给浏览器/桌面，子进程降优先级） / 全力（只留 1.0GiB，独占 GPU）
   - 显存上限只作封顶：`min(显存上限, 总显存−模式预留)`；16G 卡不要把上限填 15
   - **Fast 3 VAE 混合（实验，仅星光 2.6）**：用 slf-3 的轻量 fp16 VAE 替换 slp-26 原生 bf16 VAE 做编解码，可选编码+解码 / 仅编码器 / 仅解码器；支持解码后细节柔化（强度 0~1，σ 0.3~6.0，微纹理阈值），缓解 Fast 解码过锐。需要引擎带 `models/slf3`（20261208.0+），当前引擎没有时自动回退原生 VAE 并记录日志
   - **二次放大（自动）**：勾选「第一遍完成后自动二次放大」并选第二遍模型（星光2.6 / 星光Mini / Astra 系列，各 1x / 2x）。第一遍队列全部结束后，把成功输出重新加入列表做第二遍**仅超分**（不重复插帧），成品落在第一遍成品旁边；选星光 2.6 时沿用 Fast 3 VAE 设置，选其他模型自动关闭 Fast VAE；失败或取消不会触发；重跑时二次放大产物行会被移除
4. **插帧参数**（插帧 / 链式）：模型 Aion / Apollo / Chronos / Apollo Fast / Chronos Fast；输入帧率（自动填探测值）→ 输出帧率；慢动作倍数、并行实例（2 比 1 快约 31%）、显存占用、重复帧检测+敏感性、场景检测
5. **GPU / 编码 / 试跑 / 分段**：
   - 分段秒数 0=按显存自动（`显存GiB × 6 × 1080p面积/输出面积`，夹在 20~300s），也可手动 10~3600s；分段只作用于超分，纯插帧不分段
   - 流程：精确分割（nvenc qp18 重编码，帧对齐）→ 逐段超分 → 无损合并整片 → 插帧（整片单趟）→ 合并原音轨
   - GPU 选择、输出编码（GPU=h264_nvenc / CPU=h264_mf）、试跑帧数（0=全部；先填 10 试通）
6. **输出**：输出目录（默认输入所在目录）、文件名标注（留空按模式自动生成）、日期子文件夹、保留原音频、完成后自动关机（成功完成 60 秒倒计时，失败/取消不触发，可点「取消关机」或 `shutdown /a` 中止）
7. **进度与续跑**：日志展示步骤/进度/预计剩余时间；任务取消/失败/退出时保留已完成的临时片段（`*.part.mp4` 写完才转正），同一输入+同一套参数重跑自动跳过已完成阶段；Fast 3 VAE 配置也参与续跑标识，改动 VAE 参数不会误用旧片段；任务日志落盘到 `logs/job_日期_时间_id.log`

## 引擎调优（仅星光超分）

思路源自 **skv89/Topaz-SLP-Launcher**（MIT）：`PYTHONPATH` 挂 `slptune/sitecustomize.py`，在 neuroserver 进程内调整 SLP 模块参数，不修改 Topaz 安装文件，失败自动回退原生。原生默认：时间块 121（4n+1）、编码 tile 640/80、解码 tile 480/60。

| 预设 | 行为 |
|---|---|
| 自动（默认，推荐） | 按运行模式生效显存预算反算最大安全时间块（4n+1，上限 241），再配 VAE 上限与 tile 回退；低分辨率也会主动吃满预算，预算不足时降块保显存内完成 |
| 原生默认 | 不注入，使用引擎出厂参数 |
| 保守省显存 | 块 33 + VAE 上限（预算×0.4）+ tile 512/384，显存不足/共享内存回退时救急 |
| 自定义 | 自定义时间块（5~241，4n+1）/ VAE 上限 GB / 编码 tile / 解码 tile |

- 首次带调优选任务会自动检查 `[slp-tune] applied` 日志并缓存引擎签名结果；Topaz 升级或换机后重新验证；也可点「测试注入」真跑一次确认
- 时间块必须是 4n+1；tile 过大反而显存溢出变慢；工作集超出生效显存会被系统挤到共享内存（GPU 满载但功耗低、极慢），优先用运行模式+自动调优控制工作集

## 内部流程与兼容性说明

- 超分：`neuroserver.exe --once --filters '[{"model":"slp-26",...}]' --upscale-factor 2 ...`；Fast 3 VAE 开启时通过环境变量注入，仅对 `slp-26` 生效
- 插帧：`ffmpeg.exe -hwaccel cuvid -filter_complex '...tvai_fi=model=aion-1...'`
- 链式：超分输出作为插帧输入串行执行；二次放大只处理第一遍成功成品，不重复插帧
- FFmpeg / FFprobe 路径自动发现：引擎安装目录 → 引擎 `bin\` → 系统 PATH；Topaz 自带 ffmpeg/ffprobe 为定制构建（无 h264/hevc 软解），探测优先系统完整版并支持回退 `ffmpeg -i`
- 所有临时文件放输出目录，先写 `.part` 再原子改名；全部成功后清理，失败/取消保留已完成片段供续跑
- 超分 / 插帧偶发 0xC0000005 编译崩溃自动重试一次；Astra 系列拦截 <9 帧输入；插帧校验输出帧率 ≥ 输入帧率

## 重新打包

双击 `打包.bat`，或：

```bat
pip install pyinstaller
pyinstaller --onefile --windowed --name "Topaz星光UI" --add-data "%CD%\slptune;slptune" --workpath _build --specpath _build --distpath . topaz_ui.py
pyinstaller --onefile --console --name "Topaz星光CLI" --add-data "%CD%\slptune;slptune" --workpath _build --specpath _build --distpath . topaz_ui.py
```

（`slptune` 目录与 `topaz_ui.py` 同在，随 exe 内嵌，成品仍是单文件；exe 与构建产物不入库。）

## 项目仓库与致谢

源码在独立 git 仓库 `TopazStarlightUI`（main 分支）：`topaz_ui.py`、`slptune/sitecustomize.py`、`slptune/slpfastvae.py`、`打包.bat`、`启动星光UI.bat`、`README.md`；exe、config.json、logs 不入库。

**致谢**：

- [Topaz Labs](https://www.topazlabs.com/)：Topaz Video 引擎本体（neuroserver、ffmpeg tvai 滤镜族、模型权重与授权环境），本项目只是它的命令行调度界面
- [skv89/Topaz-SLP-Launcher](https://github.com/skv89/Topaz-SLP-Launcher)（MIT）：引擎调优的 sitecustomize 注入思路与显存安全余量策略，本项目为受启发的独立精简实现
- ComfyUI-TopazStarlight 节点包：neuroserver 调用方式、NS_ENC 编码串、tvai_fi 参数与踩坑经验来源
- **感谢B站“didiao**”将fast-3 VAE实现slp-2.6编解码，解码柔化缓解slp-2.6过锐问题。**
- [extremecoders-re/pyinstxtractor](https://github.com/extremecoders-re/pyinstxtractor)：研究阶段解包工具（仅用于学习理解，未复制其代码）
- Python 标准库 / tkinter / PyInstaller / FFmpeg：单文件零依赖桌面应用与音视频处理基础
