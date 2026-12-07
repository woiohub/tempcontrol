# 上位机（Python + PySide6 / QML）

灶台视觉温控系统的**决策与展示端**：接收两台设备的数据 → 换算温度、判断火候、执行安全策略 →
可视化、录制、把用户操作变成指令。

> 仓库里还有两个固件工程：`../firmware/`（ESP32-S3-CAM，只发视频）、
> `../firmware_heater/`（ESP32-WROOM-32，读灶台温控串口）。
> 上位机是**监听方**：启动即在 `0.0.0.0:8888`（视频 `8889`）监听，设备上电后主动连过来。

## 1. 它做什么

| 做 | 不做 |
|---|---|
| 监听 8888/8889，按 `CAPS` 认设备角色（一台温控 + 一台摄像头） | 采集图像（设备或本机 USB 摄像头做） |
| 接收/显示/保存设备已补偿的 `temp_c`、检火推断 | 温度换算、回绕补偿、饱和保持（温控节点的事）、直接读写串口 |
| 档位命令、超温防抖、自动降一档、告警 | 把阈值下发到设备（阈值属人机决策） |
| 视频显示 / 录制 MP4 / 遥测 CSV / 截图 | 自动发现设备（一期明确不做） |
| 本机偏好（阈值、保存目录、主题、监听地址）、蓝牙配网 | 自动切换视频源（只在用户确认后换） |

## 2. 安装与运行

```bash
cd host
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

依赖：`PySide6>=6.6,<6.9`、`av`（MP4 编码，wheel 自带 ffmpeg）、`Pillow`（JPEG→帧）、
`bleak`（蓝牙配网）、`opencv-python`（本机 USB 摄像头，附带 `numpy`）。
**只用 ESP32-CAM 也必须装全**——`bridge.py` 启动时会无条件导入 `usb_camera`（E-059）。

增删代码里的第三方 import 后跑一次依赖自检（静态比对 `requirements.txt` 与实际 import）：

```bash
PYTHONPATH=. python tests/test_requirements.py
```

- 首次监听 Windows 会弹「是否允许访问网络」，**必须允许**，否则设备永远连不进来（E-023）。
- PySide6 **不要升到 6.9+**：`RecordDialog` 自绘 header 依赖 `Popup.implicitHeight` 的当前行为（E-035）。

## 3. 使用流程

1. **启动即监听**，不弹配置框。地址/端口取自上次保存的配置，首次默认 `0.0.0.0:8888`。
   换端口走「设置 → 本机监听」→「应用并重启监听」，视频端口恒为 控制+1 自动跟随；
   同一节列出**本机全部 IPv4**，把它填进设备的 `host`（或配网时的「上位机 IP」）。
   设备上电后顶栏「温控 / 视频」两个药丸分别变「在线」。
2. 左侧视频区显示画面，浮层显示 FPS / 延迟 / 丢帧 / 分辨率 / 来源。
3. 右侧卡片：温度 + 60 s 曲线、灶台档位（大/中/小）、安全阈值、录制、快捷操作。
4. 录制：勾选模块（默认全选）→ 在保存根目录下**新建一个独立目录**
   `20261103_003704_录制_视频+温度+灶台+帧率/`，内含 `video.mp4` + `telemetry.csv`。
   截图同理（`..._截图/snapshot.png`）。根目录在「设置 → 数据保存」改。
5. 高温：超阈值 1 s 后自动降一档并弹告警卡；若已是小火只提示手动关火；**关火状态下绝不"降档"**。
6. 配网：设备 WiFi 连续失败 5 次后广播 `<设备名>-XXXX`，在「蓝牙配网」抽屉里扫描 → 连接 → 写入。
7. 停止服务：设置抽屉 →「停止监听」。设备会按 1→2→4→8→15 s 退避重连，不影响灶台当前火力。

### 快捷键

| 键 | 功能 |
|---|---|
| `F11` | 全屏 / 还原 |
| `Ctrl+R` | 开始 / 停止录制 |
| `Ctrl+,` | 设置抽屉 |
| `Esc` | 关闭弹窗与抽屉 |

## 4. 视频源

设置 → 视频源：**ESP32-CAM（默认）** 或 **本机 USB 摄像头**，二选一。

- **不自动切换**：选了一路就只用哪一路，另一路即使在推流也不上屏（E-050）。
- 选 `esp32` 但设备没接入 → 提示「请给 ESP32-CAM 上电/联网，或改选本机 USB」（启动有 10 s 宽限，之后限频）。
- 选 `usb` 但没插、而 CAM 在线 → 弹框询问是否切换；**不点确认就保持 USB**。

## 5. 测试

```bash
cd host
# 全量单测（unittest 部分）
PYTHONPATH=. D:/Anaconda/envs/expe/python.exe -m unittest discover -s tests

# 断言式脚本逐个跑
for f in tests/test_*.py; do PYTHONPATH=. D:/Anaconda/envs/expe/python.exe -u "$f"; done

# 全功能端到端回归（模拟两台设备，不需要硬件；改完联网/录制/蓝牙必跑）
PYTHONPATH=. D:/Anaconda/envs/expe/python.exe -u tests/test_full_function.py

# QML 离屏冒烟（改界面必跑）
PYTHONPATH=. D:/Anaconda/envs/expe/python.exe tests/qml_smoke.py

# 深/浅两套主题截图（改配色必跑）
PYTHONPATH=. D:/Anaconda/envs/expe/python.exe tests/theme_shots.py
```

> 本机默认 `python`（3.13/3.14）**没装** PySide6 与 bleak；已知可用解释器是
> `D:\Anaconda\envs\expe\python.exe`，且必须 `PYTHONPATH=.`。

| 测试 | 守什么 |
|---|---|
| `test_full_function.py` | **16 项端到端**：默认视频源 / 自动监听双设备 / 两台设备互不干扰 / 蓝牙 UUID 与扫描兜底 / 录制视频+帧率+温度且时间轴不压缩 / 端口独占 |
| `test_protocol.py` | 包头 CRC、TLV、视频帧头 u32 时间戳还原 |
| `test_net_client.py` | 真实端口 + 假设备连入：握手/心跳/遥测、同角色互斥、空闲超时 |
| `test_device_state.py` | `temp_c` 原样采信（含 >255）、补偿字段已清空断言、检火推断、`level_cmd` vs 回显 |
| `test_safety.py` | 防抖、降档目标、小火仅提醒、单事件单动作 |
| `test_paths.py` | 目录命名、同秒 `_2/_3`、非法字符 |
| `test_ble_filter.py` | 服务 UUID 命中、名字兜底、无关设备丢弃 |
| `test_server_ports.py` | 视频端口恒为控制+1 |
| `test_video_source.py` | 非活动源帧被丢弃、无设备提示、USB 打不开时弹询问且不自动切 |
| `test_toast.py` | 提示条停留时长与多条目独立 |
| `test_usb_camera.py` | 枚举与采集的降级路径 |
| `test_recorder_load.py` | 录制中主线程 p95 ≤ 80 ms（真实 `app.exec()`） |
| `qml_smoke.py` | QML 加载、`backend.xxx` 存在性、`startServer→stopServer` 回放 |
| `theme_shots.py` | 深/浅主题离屏渲染，肉眼核对对比度 |

## 6. 已知限制

1. **设备是客户端**：上位机不监听就永远等不到设备；PC 换网段后设备要重新配网改 `host`。
2. **温度只有 1 字节**（0~255℃）：超过会回绕成「真实温度-255」，**设备侧**已补偿并上报真实
   `temp_c`（E-065）；本机只接收/显示/保存，CSV 温度列只留 `temp_c`。
3. **检火是推断值**：模块没有检火位，按"下发档位 + 温度迟滞"推。
4. **档位显示用本机下发值**：设备回显只反映「最后一条被采纳命令的档位」，
   物理旋钮 / 命令未被采纳时会停在旧值，不等于火焰实际状态（E-037 决策不变，
   E-066 更正了「回显恒 `0x0E`」这一过时观察）。
5. **模块不回报分灶状态**：关单侧后无法显示"哪边还开着"。
6. **不自动发现设备**，也不自动切换视频源。

## 7. 目录结构

```
host/
├── main.py              入口：装配引擎 / provider / Bridge，启动即监听
├── requirements.txt
├── app/
│   ├── bridge.py        唯一的 QML 后端（属性 / 槽 / 信号）
│   ├── video_provider.py JPEG → QImage
│   ├── core/            protocol / net_client（会话表）/ device_state / safety
│   │                    recorder / paths / usb_camera / config_store / log_service / ble_*
│   └── ui/qml/          Main.qml（含主题令牌 th）+ components/
├── tests/               12 个测试脚本（含 16 项端到端回归）+ qml_smoke.py + theme_shots.py
└── docs/                架构设计 / 接口设计 / 配置 / 故障排查
```

## 8. 文档

| 想看什么 | 去哪 |
|---|---|
| 线程模型、模块职责、设计取舍 | `docs/架构设计.md` |
| **`backend` 全量 API**、输出文件格式（MP4/CSV） | `docs/接口设计.md` |
| QSettings 键、端口与防火墙、主题令牌 | `docs/配置.md` |
| 卡顿、录制失败、画面跳变、连不上 | `docs/故障排查.md` |
| 两端之间的全局契约 | `../docs/接口设计文档.md` |
| 版本回退后的功能体检结论、修复清单与现场自查 | `../docs/上位机功能检查报告.md` |

## 9. 维护约定

1. 改代码必查文档：本 README、`docs/` 四份、`../docs/接口设计文档.md`。
2. 修错必留档：向 `../docs/故障排查.md` 追加 `E-xxx`（现象原文 / 根因 / 改法 / 验证 / 影响面）。
3. 三条最容易回退的底线：**只有一路视频能上屏**、**档位不采信设备回显**、
   **后台线程必须有阻塞点**（不许空转）。
