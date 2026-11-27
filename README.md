# Smart Artwork Layout · 图稿自动智能排版工具

面向印花、喷绘卷材场景的 Windows 离线桌面工具：读取 JPG/PNG 图稿及尺寸，在卷宽、卷长和间距约束下自动排版，预览核对并导出 TIFF 与剩余清单。采用启发式搜索，不保证全局最优或固定利用率；生产打印前应核对输出和设备兼容性。

## 使用流程

1. 选择批次文件夹或图稿文件，检查尺寸、DPI 和张数提示。
2. 设置卷宽、卷长、间距、单卷或多卷模式以及搜索预算，开始排版。
3. 核对预览、利用率及未排图稿；按需要选择补图。
4. 停止持续搜索后导出 TIFF 和报表；如有剩余，可导出清单供下一卷导入。

完整操作及注意事项见 [使用说明](outputs/使用说明.md)；[功能说明](项目功能说明书.md)为较早的静态整理，个别选项以当前源码和使用说明为准。历史线索见 [版本与变更记录](CHANGELOG.md)。

## 从源码运行

在 Windows 安装 Python 后，在 `outputs/源码` 目录执行：

```powershell
python -m pip install -r requirements.txt
python main.py
```

也可运行 `run.bat`。具体支持的 Python 版本尚未确认；依赖版本见 requirements.txt。Windows 打包需另行安装 PyInstaller，再执行 `powershell -ExecutionPolicy Bypass -File .\build_exe.ps1`。该脚本安装依赖并将构建结果复制到 `outputs/程序/`，可能覆盖同名文件，运行前请备份。仓库不包含打包好的程序及其依赖。

## 项目结构

- `outputs/源码/`：入口、界面、排版、图稿扫描、导出、报表和打包脚本。
- `outputs/使用说明.md`、`项目功能说明书.md`：使用和功能说明。
- `docs/superpowers/`：保留的设计和实施计划，属于当时的计划，不等同于验收记录。
- `work/`：部分测试和算法评估；测试可能需要额外依赖或图形环境。原始测试数据、含本机路径的诊断脚本和构建输出未收录。

## 验证和限制

在源码目录可运行 `python main.py --selftest`；在项目根目录可运行 `python work/test_packer.py`。运行前应检查脚本可能写入的位置。完整测试范围及生产验收标准待确认。图稿按外接矩形排布，仅允许 90° 旋转；大 TIFF 可能分段，需检查切分提示。

## 许可

尚未提供开源许可证；使用和再分发权限待项目所有者明确。
