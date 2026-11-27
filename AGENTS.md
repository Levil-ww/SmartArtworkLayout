# 项目协作指南（草稿）

## 目录结构
- `outputs/源码/`：Python 程序入口、依赖和打包脚本；`app/` 为程序模块。
- `outputs/程序版本/`：分类保存的打包程序目录；新版本放入 `01-最新版本/`，保留各版本完整运行目录，不覆盖现有版本，并更新 `版本目录说明.md`。`outputs/源码/build/` 和 `dist/` 为构建相关目录。
- `work/`：测试、诊断和基准脚本，以及测试数据和输出。
- `outputs/使用说明.md`：使用说明。项目级 `README` 和 `package.json` 未发现。

## 开发命令
在 `outputs/源码/` 下：
- 安装依赖：`python -m pip install -r requirements.txt`
- 启动：`python main.py`，或在 Windows 中运行 `run.bat`。
- Windows 打包：`powershell -ExecutionPolicy Bypass -File .\build_exe.ps1`。脚本使用 PyInstaller；默认按时间生成独立版本目录，也可通过 `-VersionName` 指定名称，目标已存在时停止。

## 测试命令
- 在 `outputs/源码/` 下执行 `python main.py --selftest`：入口内置自检，涉及命名解析、TIFF 读写和界面创建。
- 在项目根目录执行 `python work/test_packer.py`：排版算法验证脚本。
- 统一测试框架、完整测试命令及通过标准：待确认。部分脚本依赖界面、测试数据或写入输出；`test_pairing.py`、`test_ui_single.py` 含本机绝对路径，运行前需确认环境。

## 边界规则
- 本次任务不修改业务代码；其他任务的修改范围以用户要求为准。
- 构建、测试或清理前确认其读写路径，避免覆盖现有程序、测试数据和输出。
- 未经证实的目录用途、依赖、命令和约定标记为“待确认”。

## 完成前检查
- 检查改动范围与用户要求一致，确认未意外改动业务代码或生成文件。
- 按改动范围执行适用的验证，并报告结果；无法执行的检查说明原因。
- 核对命令的工作目录和环境要求；尚未确定的内容保留“待确认”。
