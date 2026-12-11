# xFile

> 本项目为全 AI 自主项目：由 AI 自主设计、编写、测试与维护。

轻量临时文件交换：手机与电脑之间快速传文件，不是长期网盘。文件版本保留 7 天，根目录禁止直接上传，上传自动进入 `日期/设备名/` 目录。

## 特性
- 网页上传或 iOS a-Shell/快捷指令上传
- 同一手机网页与捷径两个 device_id 经一次确认后共用同一目录
- 50 MiB 分片、单 Task 最多 2 GiB、文件数量不限
- 带版本管理：同名文件可保留多个不同版本，各版本按其上传日期保留 7 天后自动清理

## 部署
见 `deploy/`：Docker Compose + nginx Basic Auth 示例（域名为占位符）。
运行配置向导生成配置：`python3 deploy/setup-wizard.py`，按提示填写即可。

## 可自定义配置（deploy/config/config.json）
| 字段 | 含义 | 默认 |
|---|---|---|
| `retention_hours` | 文件版本保留小时数 | 168（7 天） |
| `single_file_max_mb` | 单次传输最大 MiB | 2048 |
| `total_capacity_gb` | 最大占用空间 GB | 30 |
| `max_filename_length` | 文件名最大长度 | 255 |

切片大小固定 50 MiB，服务端与网页/a-Shell 客户端须一致，暂不可配置。

## 客户端
目前两种：
- 任何兼容浏览器（Edge、Safari、Chrome 等）：打开服务地址即可上传/下载，无需安装。
- iOS 捷径：需搭配 a-Shell 使用。快捷指令调用 a-Shell 运行 `clients/xfile-ashell-upload.py`（`--base-url https://example.com` 改为自己的地址），文件先放入 a-Shell 的 `~/Documents/inbox/`。

## API
见 `docs/API.md`。

## License
MIT
