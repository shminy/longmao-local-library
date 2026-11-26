# 龙猫本地音库

本地优先的音频素材管理工具。扫描本地磁盘建立索引，支持内容 hash 去重、静默增量扫描、音频参数读取、分类/中文名/标签标注、在线音源搜索，以及可插拔的工作台与打标插件。

**主体开源免费（MIT）；插件为独立仓库，单独授权，不含在本仓库内。**

## 功能

- 内容身份：`sha256(文件完整内容)`，相同内容不重复入库
- 静默扫描：NTFS USN Journal 优先，`ReadDirectoryChangesW` 降级；启动对账补上应用关闭期间的变更
- 增量处理：`size + mtime` 快速跳过，只对新文件/变化文件计算 hash
- 本地 + 在线双 Tab 搜索：本地结果独立分页，在线结果来自 ccMixter 等开放音源，逐条标注许可
- 插件宿主：workspace 工作台插件（如购物车）与 tagger 打标插件，统一安装/启停/卸载
- 本地数据：`library.db`、配置、日志、模型均不进入源码仓库

## 目录

```text
.                源码根目录（本仓库）
├── app.py           桌面外壳 / 托盘 / 启动器
├── server.py        本地 HTTP 服务与 API
├── index.html       前端页面
├── plugin_host.py   workspace 插件宿主（路由 / UI 注入 / 安装）
├── plugin_framework.py  tagger 插件框架（子进程 JSON 协议）
├── scan_engine.py / audio_meta.py / tagger.py ...  核心模块
├── assets/          图标与静态资源
├── lists/           预制清单模板
├── docs/            使用与格式文档
├── build_app.py     打包 exe
├── build_plugin.py  生成 .kbplugin 包（开发插件用）
└── dev_check.py     全量契约自检
```

插件源码在独立仓库：workspace 购物车、tagger 打标插件均不在本仓库。运行时插件安装在 `%APPDATA%\本地曲库\plugins\`。

## 源码运行

环境：Windows 10/11，Python 3.11+。

```bash
pip install -r requirements.txt
python app.py
```

浏览器访问 `http://127.0.0.1:18770`。

## 自检

```bash
python dev_check.py --full
```

## 打包

```bash
python build_app.py
```

产物写入 `本地曲库_App/本地曲库.exe`。exe 带 `requireAdministrator` 清单，用于读取 NTFS USN Journal；拒绝授权或文件系统不支持时降级到普通监视与启动对账。打包产物不含任何插件、素材索引或本机路径。

## 许可

主体代码：MIT，见 [LICENSE](LICENSE)。
插件：独立仓库，商业授权，不随本仓库分发。
