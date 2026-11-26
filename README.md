# 龙猫本地音库

<p align="center">
  <img src="assets/app.png" alt="龙猫本地音库" width="120">
</p>

<p align="center">
  <b>本地优先的音频素材管理工具</b><br>
  扫描本地磁盘建立索引，支持内容去重、静默增量扫描、在线音源搜索与可插拔工作台。
</p>

<p align="center">
  <a href="https://github.com/shminy/longmao-local-library/releases">下载安装包</a> ·
  <a href="#功能">功能</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="https://github.com/shminy/longmao-local-library-plugins">付费插件</a>
</p>

---

## 下载

| 平台 | 版本 | 文件 | 说明 |
| :--- | :--- | :--- | :--- |
| Windows 10/11 (x64) | 最新 | [local-library-win-x64.zip](https://github.com/shminy/longmao-local-library/releases/latest/download/local-library-win-x64.zip) | 免安装，解压即用，含 Python 运行时 |
| Windows 10/11 (x64) | 源码 | [Source code](https://github.com/shminy/longmao-local-library/archive/refs/heads/main.zip) | Python 3.11+，自行安装依赖 |

安装包**不含任何素材索引、音频文件或本机路径**，数据库在首次运行时新建。插件单独分发，见[付费插件](#付费插件)。

## 功能

- **内容身份**：`sha256(文件完整内容)`，相同内容不重复入库
- **静默扫描**：NTFS USN Journal 优先，`ReadDirectoryChangesW` 降级；启动对账补上应用关闭期间的变更
- **增量处理**：`size + mtime` 快速跳过，只对新文件/变化文件计算 hash
- **双 Tab 搜索**：本地结果独立分页，在线结果来自 ccMixter 等开放音源，逐条标注许可
- **插件宿主**：workspace 工作台插件（购物车）与 tagger 打标插件，统一安装/启停/卸载
- **版权分析**：购物车清单按 license 汇总，导出报告

## 界面

<p align="center">
  <img src="assets/app.png" alt="主界面" width="600">
</p>

## 快速开始

1. 从 [Releases](https://github.com/shminy/longmao-local-library/releases/latest) 下载 `local-library-win-x64.zip`，解压
2. 双击 `本地曲库.exe`（需管理员权限读取 NTFS 变更日志；拒绝后可普通扫描）
3. 浏览器打开 `http://127.0.0.1:18770`
4. 在设置里添加素材目录，点「扫描曲库」，等待建立索引
5. 搜索框输入关键词，本地/在线双 Tab 切换结果

## 源码运行

```bash
pip install -r requirements.txt
python app.py
```

自检：

```bash
python dev_check.py --full
```

打包：

```bash
python build_app.py
```

## 目录结构

```text
.                       源码根目录
├── app.py              桌面外壳 / 托盘 / 启动器
├── server.py           本地 HTTP 服务与 API
├── index.html          前端页面
├── plugin_host.py      workspace 插件宿主
├── plugin_framework.py tagger 插件框架
├── scan_engine.py / audio_meta.py / tagger.py ...  核心模块
├── assets/             图标与静态资源
├── lists/              预制清单模板
├── docs/               使用与格式文档
├── build_app.py        打包 exe
├── build_plugin.py     生成 .kbplugin 包
└── dev_check.py        全量契约自检
```

## 付费插件

主体程序开源免费（MIT），但 Workspace 工作台插件与打标插件为**独立商业仓库**，需单独授权：

- 仓库：[longmao-local-library-plugins](https://github.com/shminy/longmao-local-library-plugins)
- 包含：购物车工作台 `kb.cart`、音效自动打标 `audio-tagger` 等
- 安装：主体程序「插件管理」页点「安装插件」，选择 `.kbplugin` 文件

未经授权不得复制、修改、再分发或用于商业项目。

## 许可

主体：[MIT](LICENSE)。插件：商业授权，见插件仓库。
