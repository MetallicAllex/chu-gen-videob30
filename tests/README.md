# 渲染回归与本机验收

从项目根目录运行，使用安装了项目依赖的 Python。便携版可将 `python` 换成 `runtime/python.exe`。FFmpeg / FFprobe 放在项目根目录或 PATH。

```bash
python tests/test_archive_runtime_regressions.py
python tests/test_archive_ui_regressions.py
python tests/test_auth_download_regressions.py
python tests/test_render_audit_regressions.py
python tests/test_paths_io.py
python tests/test_quad_backend_chain.py
python tests/test_quad_remaining_edges.py
python tests/test_quad_frame_reuse.py cpu
python tests/test_quad_frame_reuse.py vulkan
python tests/test_final_video_cache.py
python tests/test_island_cache.py
python tests/test_island_body_copy.py
python tests/test_island_cache_gc.py
python tests/test_media_probe.py
python tests/test_encoder_presets.py
python tests/test_decode_threads.py
python tests/test_render_freshness.py
python tests/test_quad_kernel_branch.py cpu
python tests/test_quad_kernel_branch.py vulkan
python tests/test_quad_composition_cache.py cpu
python tests/test_quad_composition_cache.py vulkan
python tests/test_island_copy_digest.py
python tests/test_body_copy_probe_reuse.py
python tests/test_concat_temp_ownership.py
```

- 后端链：模拟初始化与失败回退，不要求真实 GPU。
- 边界回归：清单完整性、重复配置与取消传播、阻塞编码收尾、队列归因、公共素材指纹及音频 RMS 缓存失效。
- 缓存回归：成片、主体/转场与容量回收分别测试；回收测试验证字节预算、最近使用顺序、当前条目保护、链接拒绝和取消传播。
- 主体直拷：使用真实 FFmpeg 验证三种窗口的逐帧源视频一致性、归一音频 PCM、兼容性拒绝、异常/取消清理、冷热缓存及最终验证失败后的全主体回退。
- 媒体探测：验证同轮查询复用、内容身份变化、返回数据隔离及子进程超时/取消。
- 帧复用：需要真实 CPU/Vulkan 后端，检查开关复用后的逐像素一致性、上传次数、可变输入、尺寸变化和输出数组独立性；CPU 与 Vulkan 分别运行，不跨后端要求逐位一致。
- 渲染回归：自造媒体检查缓存、片段与拼接行为；需要 FFmpeg，包含历史源码对比检查，在完整 Git 仓库运行。

## 2026-12-03 缺陷修复回归

本轮使用随包 Python 3.12.10 和 FFmpeg 7.1，新增 54 项针对性检查全部通过：

- `test_archive_runtime_regressions.py`：16 项，覆盖用户名路径边界、同秒及并发存档分配、失败清理保留旧档、完整存档身份绑定、索引边界、增删成绩后的视频选择合并和动态 `_pth` 选择。
- `test_archive_ui_regressions.py`：3 项，通过 Streamlit AppTest 使用临时存档验证跨档/跨用户重新加载、解锁、保存，以及短列表、负索引和空列表。
- `test_auth_download_regressions.py`：18 项，离线验证令牌刷新、临时错误保留授权、嵌套响应不被修改、下载 partial 隔离和同次重试续传，以及多次 fragment 重跑后删除最后一个标记。未访问网络或真实凭据。
- `test_render_audit_regressions.py`：17 项，覆盖背景替换/探测失败、无清单及 legacy 片段失效、Writer 失败和锁冲突清理、活跃暂存保护，并用真实 FFmpegWriter 短片验证音视频轨道及子进程资源释放。

已有边界回归 7 项、编码预设 10 项、路径与 I/O 52 项通过；媒体探测、最终成片缓存和转场缓存脚本通过，包含真实 FFmpeg 短素材的冷/热缓存检查。路径扫描仅排除 `_cpu_bench_tmp` 历史生成目录，其中存在不属于应用源码的实验脚本语法错误。应用模块 `compileall` 和 `git diff --check` 通过。当前随包解释器的隔离启动预检通过；动态 Python 版本选择有模拟检查，未构建或验收 Python 3.13 运行时。

扩展检查尚有两处未通过：`test_render_freshness.py` 的经典渲染、缓存、取消、转场和 Writer 分组通过，但在 DD 组首次实际 Quadrants 渲染时抛出 `主片段渲染失败: Quadrants GPU 加速不可用`，同时出现 Quadrants 全局缓存锁失败；其他测试结束后串行重跑结果相同，未计为整套通过。`test_ffmpeg_merge.py` 的普通合并及包内 FFmpeg 查找检查通过，G4 模拟只更新下载器、保留旧 RenderIO 的安装时抛出 `FileNotFoundError: 未找到 ffmpeg`；此单文件热修复兼容场景未在本轮修改。未验证完整 Best50 长任务、音画事件同步或真实网络授权/下载。

## 最终成片缓存

经典、Quadrants 与回退路径在片段渲染/清单检查完成后，按实际有序片段内容 SHA256、公共背景/BGM 内容、转场、编码器、码率、帧率和处理版本查找成片缓存。命中时跳过转场拼接和音频处理；界面显示“复用已验证成片”。缓存记录位于成片旁的 `.mp4.cache.json`，只有成功音频处理、FFprobe 确认音视频轨道与正时长后才原子发布；音频降级、失败、取消不记录。旧成片没有记录时会重新组装一次，勾选强制覆盖会绕过命中。

`test_final_video_cache.py` 覆盖三路径接线、同大小同时间戳内容替换、参数/素材/顺序/缩短失效、损坏记录与成片、不完整清单、验证期间替换和发布时取消。真实 128×72/30fps 两段一秒素材加 0.2 秒转场，本机首次组装 1.199 秒，缓存命中 0.045 秒（包括内容校验）；此数值不是完整 Best50 基准。命中仍需读取片段、公共素材和成片内容，磁盘较慢或长片时有相应 I/O 成本。此缓存不会补救上游错误复用的片段。片段新鲜度现纳入公共背景，以及有声信息片段的 BGM；主片段使用自身谱面音轨，静音信息片段也不依赖 BGM。素材身份含解析路径、device/inode、纳秒级 mtime/ctime 和大小，可识别同秒同大小修改及切换路径，不作为内容 SHA256 的替代。音频 RMS 缓存同样按文件身份失效，仅缓存测量期间身份未变的成功结果。旧指纹首次运行将重建；未建立清单或仍标记为 legacy 的历史片段缺少可核验指纹，首次也会重新渲染，成功后按真实片段签名复用。

## 缓存 I/O、探测与临时目录

IslandCache 写入未命中条目时，将复制与 SHA256 合并，已渲染源文件完整读取由三次减少为两次；缓存暂存目标仍独立读取校验，命中路径的目标校验也保留。`test_island_copy_digest.py` 覆盖读取次数、同大小恢复 mtime 的修改、复制损坏、可选缓存 I/O 失败和取消。FinalCache 前后输入扫描用于覆盖输出验证及 normalize 期间的素材变化，保留不删。

BodyCopy 将完整 stream/extradata 与有界 packet/hash 查询合并；仅在自己拥有的原子重命名前后文件身份一致时迁移候选探测结果，外部重命名和身份变化仍重新验证。完整 AVCC、严格解码、帧数预算及取消检查不变。`test_body_copy_probe_reuse.py` 覆盖实际字段等价、查询次数、重命名身份变化、预算及取消；真实主体直拷回归仍通过。

拼接默认创建独立 `concat-*` 工作目录，返回成片和目录归直接调用者所有，消费后由其清理；可显式传入独占 `work_dir` 由调用者持有。SafeRender 在缓存未命中时延迟创建自己的目录，直到最终校验/音频处理完成或取消后才清理，命中不分配目录；worker 不再删除整个共享临时根。`test_concat_temp_ownership.py` 覆盖并发调用、消费期间存活、失败/取消及清理错误，缓存和渲染回归同步检查新生命周期。

## 覆盖区域 kernel 优化

`runtime/python.exe tests/test_quad_kernel_branch.py cpu --benchmark`（或 `vulkan`）对照冻结的旧 kernel，覆盖 289 个精确像素用例。谱面硬覆盖区域直接读谱面，不再计算被覆盖的背景与成绩板。2026-11-16 本机 1080p、1187×668 谱面、3 组驻留输入、8 轮各 60 帧交替顺序微基准：CPU 中位 2.522→2.257 ms/帧，Vulkan 0.1933→0.1513 ms/帧。预热后关闭 profiling、每批前后同步；不含上传、读回、编码和启动，因此不是端到端提速比例。CPU/Vulkan 均通过全部像素用例。

## 性能诊断（主动开启）

设置 `QUAD_PROFILE=1` 后，Quadrants 合成器输出背景准备/上传、谱面上传、kernel、读回的耗时及调用次数，流水线另输出主线程等待输入队列和输出队列的耗时，以及各队列产帧数、峰值深度、满队列超时次数和 put 阻塞时长。队列统计用于区分解码生产慢（主线程等待输入）与编码消费慢（输出 put 阻塞）；队列峰值是并发采样值，`full` 是 100ms put 超时次数，`blocked` 是阻塞事件数。时间按输出帧数归一化；构造时的静态图层上传不计入。诊断会在设备阶段前后同步，会改变流水线重叠，仅用于定位，不能代替关闭诊断后的端到端基准。阶段时间来自不同线程，不能直接相加作为总耗时。默认关闭诊断，不额外同步。

2026-11-16 队列归因复测：实际 Vulkan，输出 1920×1080/60fps/300 帧，背景输入 1080p30、谱面输入 960×540/60fps，libx264 5000k。四种模式各两次：仅解码 2.40–3.42 ms/帧，解码+合成 15.05–17.64，解码+编码 5.39–6.46，完整流水线 15.97–20.54。完整流水线的输出入队阻塞为 0，队列峰值 2/8；背景生产者入队阻塞 6.45–8.73 ms/帧。因此这些样本不支持把输出队列判为主要瓶颈，也不能将并行运行时的解码阶段耗时全部视为解码器本身成本。未区分 GIL、CPU 或内存争用，保留现有生产解码路径。上述为开启同步诊断的固定顺序短样本，不是提速对照；流水线计时不含输入/合成器构造、编码器启动与最终收尾。最终渲染回归 217 项、边界回归及 CPU/实际 Vulkan 帧复用测试通过。

渲染流程显式启用 `FrameCompositor(reuse_frames=True)`，复用同一不可变输入帧对象的上传。内部渲染器另在 GPU 且所有动态输入帧率不超过输出一半时复用未淡入淡出的基础合成，仍逐帧应用淡入淡出并交出独立数组；任一输入对象改变即重新合成。CPU 或任一输入帧率较高时直接走原合成路径。公共合成器默认 `reuse_frames=False`，继续支持原地修改数组；自行启用时必须保证输入对象内容不被原地修改。

`test_quad_composition_cache.py` 验证像素、独立输出、下游修改不污染缓存、输入身份变更、逐帧淡入淡出与生产启用条件。1080p 30→60fps Vulkan 合成短测（含上传、读回及缓存复制，不含编码）中位 5.405→4.774 ms/帧；无重复输入强制开启反而回退约 30.5%，CPU 重复样本收益也仅约 2.9%，因此采用上述保守门控，不宣称全场景或端到端提速。正常批量渲染 fade=0，未增加设备淡入淡出融合。

2026-11-16 本机复测：CPU/Vulkan 帧复用像素测试、边界回归和后端链 34 项通过。真实 5 秒 1080p60/libx264 样本中，30fps 谱面上传从 300 次降至 150 次，kernel/读回仍为 300 次；10 个对照成片均为 300 帧，同源成片解码后的音视频 SHA256 一致。30fps 样本关闭/开启复用耗时两轮分别为 5.63/5.06 秒、13.04/11.89 秒；60fps 样本无重复输入，耗时也明显波动，因此不据此宣称稳定提速比例。未覆盖完整 Best50 长任务和 CUDA 实机。

CPU 后端的合成 kernel 直接写独立 NumPy 输出，完成同步后交给编码线程；GPU 后端继续通过设备缓冲读回。每帧仍独占数组，不复用编码队列尚未消费的输出。CPU 诊断显示 `kernel` 和 `output_sync`，不再单列 `readback`；同步耗时可能已包含在 kernel 调用中。

当前捆绑的 Quadrants 1.3.3 中，`Ndarray.to_numpy()` 会分配主机数组并同步；公开接口没有可供这里使用的异步 D2H/固定页主机缓冲传输。CUDA/AMDGPU 的 stream/event 不等于异步读回接口，Vulkan/CPU/Metal 的 stream 操作则为 no-op。因此本轮未接入异步回读或可被编码线程持有时覆盖的双缓冲；现有编码线程与下一帧渲染的重叠仍保留。

2026-11-16 CPU 输出路径复测：1080p 合成输出微基准旧路径 6.60/6.66 ms、新路径 3.64/3.54 ms；5 秒 1080p60/libx264 真实片段串行 A/B，旧路径 7.01/6.90 秒，新路径 6.11/5.85 秒；四个成片均为 300 帧、5 秒，解码后的音视频 SHA256 完全一致。CPU/Vulkan 像素测试覆盖 main、带底板 info、纯背景 info 和输出持有期间后续合成。此结果只代表本机样本，不作为完整 Best50 或 GPU 加速比例。

## Vulkan 主机输出缓冲实验（本地脚本，未接入生产）

2026-11-16 使用相同输入做串行 baseline/direct/pool/pool/direct/baseline 对照。1080p 静态合成微基准：现有设备输出再 to_numpy 为 4.30/4.28 ms，新主机数组为 4.06/4.24 ms，十个主机数组循环复用为 2.69/2.59 ms；像素相等。慢速编码消费测试确认写入返回后才归还数组，20 帧正确、池中十个缓冲全部归还。此实验仅覆盖正常完成的所有权，异常/取消资源回收尚未作为可上线实现验证。

真实 5 秒 1080p60/libx264 片段：baseline 5.326/6.346 秒，direct 5.886/6.305 秒，pool 6.494/6.069 秒，未显示稳定端到端收益，因此保持生产默认输出路径。六个输出均为 300 帧、5 秒，解码后的音视频 SHA256 分别完全一致。当前样本解码阶段约 14–17 ms/帧，与合成/编码并行，微基准改善无法直接推算为整段收益。实验使用本地 `_quad_buffer_experiment.py`、`_run_buffer_serial.py` 和 `_verify_buffer_outputs.py`，未修改正式合成器/流水线，未验证完整 Best50 和其他 GPU。

## FFmpeg 解码缩放管道实验（未接入生产）

2026-11-16 本地 `_quad_decode_experiment.py` / `_run_decode_serial.py` / `_verify_decode_experiment.py` 对比现有 OpenCV 解码+BGR resize 与 FFmpeg scale 后经 raw BGR 管道输出。固定 1055 素材、5 秒、1080p60、libx264 5000k，每个后端按 OpenCV/FFmpeg/FFmpeg/OpenCV 串行运行：CPU 现有 6.237/6.108 秒，实验 8.007/7.421 秒；Vulkan 现有 5.320/5.427 秒，实验 6.310/6.335 秒。当前管道方案没有端到端收益，保留现有生产解码路径。实验固定解码 threads=2、filter_threads=1，结论不代表所有 FFmpeg 配置或硬解方案。

FFV1 帧索引夹具验证 100 次取帧，包含非整帧起点、越界起点、30→60/30→15、循环和 EOF 保持/不保持；与现有 reader 的帧像素及 current_pos 相等。八个真实输出均为 1920×1080、60fps、300 帧、视频 5 秒，音频时长误差小于 50ms，解码音频 SHA256 相同。真实素材与现有路径像素不相等：三个样本同尺寸解码 MAE 约 1.18/3.94/4.03（8 位通道值），缩放后约 2.84/4.25/5.11；先转 BGR 再缩放也未消除差异。夹具验证不等于真实 VFR/非零 PTS 的 seek 等价性，像素差异原因尚未全部定位。实验子进程没有生产 RenderJob 取消登记，不可直接替换正式 reader；没有完整 Best50/其他 GPU 验证。

## 仅谱面 FFmpeg 混合解码（未接入生产）

2026-11-16 `_run_mixed_decode.py` 使用背景 OpenCV，仅谱面 FFmpeg；另测先转 BGR 再缩放的混合版本。每组按 OpenCV/mixed/mixed_bgr/mixed_bgr/mixed/OpenCV 串行运行，共 24 次，固定输出 5 秒、1080p60、libx264 5000k。输入 1055 为 1920×1080/60fps，2218 为 852×480/约30fps（起点 52 秒）；这里 30/60 指素材帧率，输出始终 60fps。两次平均秒数：CPU/1055 现有 5.375、mixed 5.360、mixed_bgr 5.415；Vulkan/1055 5.239、4.986、6.130；CPU/2218 4.600、4.628、4.654；Vulkan/2218 3.861、4.471、4.594。只有 Vulkan/60fps 样本的普通混合路径约快 4.8%，30fps 样本反而慢约15.8%，没有稳定通用收益，生产路径保持不变。每组仅两次，固定镜像顺序不能排除温度、缓存和系统负载影响。

`_verify_mixed_decode.py` 验证全部 24 个输出均为 1920×1080/60fps/300 帧/5 秒，音频时长误差小于 50ms，同素材解码音频 SHA256 相同；这不证明音画事件同步或真实素材 seek 完全等价。成片谱面区域每 30 帧抽样（带有编码差异）：普通混合 1055 MAE 3.25、p99 36、超过 8 灰阶通道约10.3%；2218 MAE 4.61、p99 23、超过8约17.8%。BGR-first 未消除差异。生成局部比较图片，但当前模型不支持图像输入，未完成人工观感判断。仍缺真实时间索引等价性、VFR/非零PTS、取消子进程登记等生产验证，因此不接入。语法检查和 git diff --check 通过；无完整 Best50 或其他后端验收。

## 主体与转场片段缓存

主体窗口默认仍精确 seek 后重编码统一 CFR、像素格式和音频时间线。新增保守的视频直拷路径：仅显式 `libx264/ultrafast`、无 B 帧的 Constrained Baseline AVC、目标 CFR/方形像素/逐行 yuv420p、无旋转变换、两端 IDR（或文件末尾）及实际转场 codec/extradata/timebase 完全相同才尝试。探测与完整源 AVCC 检查有取消点、30 秒子进程超时、每文件 36000 帧/600 秒和缓存包数量上限；其他情况保留重编码。音频始终沿用原 48kHz stereo AAC 归一流程。候选视频包必须与源窗口逐包相等，并通过严格 A/V 解码；组件及最终成片还检查包顺序和 PTS/DTS 网格。仅该路径在最终 concat 关闭自动 SPS/PPS 注入（`auto_convert=0`）；任一组件或成片校验失败，全部主体回原缓存键重编码并走原 concat。策略单独进入主体缓存键，成片流水线版本升至 3。这里验证的是受限条件下的正确性，不保证直拷连同探测和全解码的总耗时一定更短，也未修复原 concat 的逐段 AAC padding。

`python tests/test_island_body_copy.py` 使用真实运动素材检查头部、中部和 EOF 窗口：105/90/105 帧逐帧等于源窗口，归一音频 PCM 等于原主体重编码；三主体与两转场组成 330 帧成片，冷缓存实际复制三主体，热缓存零编码。强制最终校验失败后，三个主体均重编码，成片逐帧和 PCM 与原流程相同。另检查非 IDR 切点、B 帧、帧率、extradata、timebase、不正确候选、子进程失败和取消清理。最终 MP4 允许原 AAC priming 导致的共同正起点偏移，以及仅最后 sample 的 `duration=tick-offset`；中间 sample 和其他尾部时长仍拒绝。本机最终运行 7 组测试通过（28.167 秒，322 条真实命令均返回 0），包括末包/中间包时长差一 tick 的拒绝检查。这些短素材验证不代替完整 Best50、VFR 或硬件编码验收。

`python tests/test_island_cache.py` 使用模拟异常及真实 128×72/30fps 三段素材验证持久缓存。缓存位于存档视频目录 `.island_cache`，不受临时目录清理影响。键包含实际输入 SHA256、主体/转场类型、实际裁剪窗口、codec/bitrate/fps 和流水线版本；仅转场键包含效果名称。命中先复制到本轮临时目录，再对实际副本做完整SHA256校验；省去复制前对缓存媒体的重复哈希，不以stat代替内容验证。新片段验证音视频轨道、正时长、目标时长和输入稳定后原子发布。强制渲染跳过片段复用。缓存写入失败保留已验证的本轮片段；取消继续传播，已完成片段可供续跑复用。

2026-11-16 本机测试通过：首次三主体+两转场共编码5段约1.79秒，再次复用5段约0.53秒，解码音视频 SHA256 一致。替换中间源只新编码1主体+2转场；换效果只新编码2转场；缩短名单只新编码新末段的主体窗口。另覆盖同尺寸/mtime源变化、参数变化、损坏记录/媒体、缓存写失败、取消发布、异常短媒体和强制重建。成片缓存、流水线边界测试及34项模拟后端链回归通过。这里复用的单位是实际渲染出的片段：若上游累计背景偏移导致后续片段变化，后续缓存也会失效，不能承诺只修改一首始终仅重编码三段。未测完整Best50、硬件编码器混合回退；缓存通过 `ISLAND_CACHE_MAX_BYTES` 环境变量限制完整缓存条目的总字节数，默认10 GiB。每次复用或发布后按显式记录的最近使用时间淘汰旧条目；当前正在使用的一个条目受保护，单个条目超过上限时可能暂时超额。设置0会淘汰其他完整条目；无效值回到默认值。只清理完整、符合64位十六进制键名和记录格式的媒体/记录对，忽略暂存、损坏记录、符号链接和 Windows reparse point；因此异常遗留文件不计入此软上限。扫描只读小记录，不重新哈希全部媒体。首轮增加哈希、验证和复制I/O，收益主要在后续局部重建。缓存复制使用分块取消检查；后续媒体探测优化已将拼接 ffprobe 纳入任务取消和超时管理。

## 拼接媒体探测复用与超时取消

`python tests/test_media_probe.py` 检查每轮结构化元数据复用、文件变化重新探测、返回对象隔离、失败不缓存，以及真实子进程超时/取消。`MediaProbe.probe_session` 仅在一次拼接期间保存结果，按绝对路径、inode、size、mtime_ns、ctime_ns 区分文件；嵌套直接拼接共享同轮结果。统一查询格式时长和所有轨道（含音频时长/帧率），供主体、转场、媒体校验和最终时长检查使用。ffprobe 通过任务登记运行，单次上限15秒，超时终止并回收子进程；原有时长读取仍最多重试5次。版本/硬件能力探测及渲染器其他探测未在此次统一范围。

2026-11-16 三段真实媒体冷拼接：本轮复用9次探测，禁用会话复用26次；解码音视频SHA256相等。对应样本拼接约1.02秒和1.88秒（单次对照，不作为稳定加速比例）。每轮只对未变化的同一路径身份探测一次，新生成/复制的临时片段仍需独立验证。媒体探测、主体/转场缓存、成片缓存、流水线边界测试通过；超时夹具0.15秒触发、取消夹具0.2秒触发，均在5秒内退出。没有完整Best50验收。

## 编码预设与解码线程

渲染页选择具体编码器后，可选择其专属速度预设；“保持默认”保留原有配置。NVENC H.264/HEVC 固定使用 p4，历史配置中的 p1/p7 等其他值会回落至 p4；软件编码、QuickSync、AMF 仍验证各自合法值，切换编码器不会沿用其他编码器的预设。预设加入片段、主体/转场和成片缓存指纹；硬件失败退回其他编码器时丢弃原预设，使用该回退路径原来的默认值。较快预设与相同码率不等于相同画质，请按输出质量选择。

`QUAD_DECODE_THREADS=1` 到 `64` 可为 Quadrants 的 OpenCV FFmpeg 解码指定线程数；默认0或不设置保持 OpenCV 原生行为。非法值、属性缺失、打开失败或实现忽略该设置时释放试探句柄并回到原生打开方式。AV1 的后续 MSMF 选择逻辑保持原状。这是调优选项，并非所有机器上线程越少越快。`test_encoder_presets.py` 与 `test_decode_threads.py` 验证默认兼容、参数传递、指纹和回退。

## 真实素材验收（主动运行）

使用现有存档的前两条主片段，各取 1.5 秒，输出至自动清理的系统临时目录。测试不会改写原存档。需先生成成绩图、下载谱面视频，前两条应为不同曲目且源视频足够长。当前固定测试 1280×720、60 fps、libx264，GPU 后端负责合成。

Bash 示例：

```bash
QUAD_ACCEPTANCE_ARCHIVE=b30_datas/<user>/<save>/video_configs.json QUAD_DEVICE=cuda python tests/test_quad_live_acceptance.py
```

PowerShell 示例：

```powershell
$env:QUAD_ACCEPTANCE_ARCHIVE = 'b30_datas/<user>/<save>/video_configs.json'
$env:QUAD_DEVICE = 'cuda'
python tests/test_quad_live_acceptance.py
```

分别设置 `QUAD_DEVICE=cuda`、`vulkan`、`cpu` 可对照后端。测试要求实际后端匹配指定值，不接受静默回退。

覆盖：首次生成、完全复用、只改单段、真实帧流水线取消与续跑、顺序调整与清单缩短、转场 FFmpeg 子进程取消、同进程重复调用公开入口及成片音视频轨道/时长。它不检查人工观感、口型同步、显存峰值，也不能替代完整 Best50 长任务验收。转场取消在实际子进程登记时触发，用于检验终止和异常传播，不模拟随机编码进度。

2026-11-15 本机短片验收：CUDA、Vulkan、CPU 均通过完整流程（含转场子进程取消）。完整渲染回归 216 项、模拟后端链 34 项通过。实际测试日志与媒体仍被忽略，不随代码提交。
