# Spec：购物车插件化（A1+B1+C1+D1）

状态：待人工审阅。审过之前不写任何代码。

## 1. 范围

### 1.1 本次做
- workspace 插件宿主（最小可用）：manifest 校验、`register(ctx)`、路由注册、iframe UI 注入、插件自带 db、migrations
- 购物车整体迁入 `plugins/kb.cart/`：12 个后端 API、整页工作台、候选面板、projects/cart 表
- 数据：主库 cart/projects 为测试数据，直接丢弃；插件 cart.db 由 migrations 新建并自管
- `.kbplugin` 包生成 + 本地安装入口
- 本体瘦身：`index.html` / `server.py` / `audio_meta.py` 删除购物车代码
- `dev_check.py` 契约同步改造

### 1.2 本次不做（拍板排除）
- 签名校验、LLM 代理、权限勾选页、在线安装索引、多语言
- 现有打标插件框架（`plugin_framework.py`）一行不改
- 在线音源、双 Tab 等本次不动

## 2. 架构

### 2.1 插件根路径（按设计文档）
插件根 = `%APPDATA%\本地曲库\plugins\`，与 exe 和 `KB_DATA_DIR` 分离，一处安装全局可见。
插件目录 = `%APPDATA%\本地曲库\plugins\kb.cart\`；插件数据（cart.db / exports）全部在插件目录内，由插件管理。
打标插件仍用原有 `<KB_DATA_DIR>/plugins`（本次不改 `plugin_framework.py`），两类插件目录职责不同。

### 2.2 包结构
```
plugins/kb.cart/
├── manifest.json
├── plugin.py              # register(ctx)
├── ui/index.html          # iframe 入口（全屏工作台）
├── ui/app.css
├── ui/app.js
├── migrations/001.sql     # projects / cart 建表
└── README.md
```
`.kbplugin` = 上述目录打 zip；安装时解压到 `%APPDATA%\本地曲库\plugins\kb.cart\`。

### 2.3 manifest
```json
{
  "id": "kb.cart", "name": "购物车", "version": "1.0.0",
  "kind": "workspace", "apiVersion": 1, "minHostVersion": "1.4.0",
  "entry": "plugin.py",
  "ui": { "entry": "ui/index.html", "mode": "iframe", "width": "full" },
  "permissions": ["library.read", "fs.write:plugin_data"],
  "dataDir": "cart.db"
}
```

### 2.4 宿主 `plugin_host.py`（新文件）
- `discover()`：扫 `%APPDATA%\本地曲库\plugins\*/manifest.json`，校验 `kind` / `apiVersion`，失败隔离写 errors.log
- `load_all()`：调各插件 `register(ctx)`
- `PluginRegistry`：`routes[(method, path)] = handler`，`ui_entries[]`
- `ctx` 注入能力：
  - `ctx.library.query(...)` — 只读查主库 `files`
  - `ctx.library.path_of(id)` — 显式申请路径（导出用）
  - `ctx.fs.plugin_path(sub)` — 仅插件数据/导出目录
  - `ctx.db` — 插件 `cart.db` 连接
  - `ctx.register_route(method, path, fn)`
- 路由统一入口 `/plugins/<id>/*`；静态 UI 从 `/plugins/kb.cart/ui/*` 读

### 2.5 `server.py` 挂载
- `import plugin_host`，启动时加载插件（失败不阻断主程序）
- `do_GET` / `_do_POST_inner` 头部加 `if p.startswith('/plugins/'):` → 分发到插件路由
- 首页注入：顶栏按钮容器 `#pluginTools` + 全屏 `<iframe id="pluginFrame">`，由宿主按 manifest 生成

### 2.6 iframe 桥接（最小版，不引 stream token）
- 宿主 → 插件：`{type:'add', id}`（列表行「+」）、`{type:'libraryChanged'}`
- 插件 → 宿主：`{type:'play', id}` → `safePlay()`；`{type:'reveal', id}` → `revealPath()`；`{type:'toast', msg}`
- 频谱：插件发 `{type:'spec', id, reqId}` → 主程序复用 `specCache`/FFT 算出 `Float32Array`（64 bins + 240 wave）→ 回传 `{type:'specResult', reqId, bins, wave, sr, dur, peakHz}` → 插件仅把数据画到自己的 canvas；**FFT 算法不重写**

## 3. 后端迁移清单

### 3.1 从 `server.py` 移出
- 表：`projects` / `cart` / 4 处 ALTER / `idx_cart_proj`（L310-344）
- 辅助函数（L850-975）：`list_templates`、`get_template`、`ZH_BY_EN`、`CAT_FOR`、`item_tokens`、`score_file`、`auto_match`、`row_dict`、`annotate_reuse`、`ensure_project`
- GET 路由（L1209-1450）：`/api/templates`、`/api/projects`、`/api/cart`、`/api/cart/export`、`/api/cart/candidates`、`api_cart_candidates`
- POST 路由（L1790-1979）：`/api/projects/remove`、`/api/cart/load|automatch|add|set|reuse|clear_all|remove|note|copy_to_project`
- 插件内路径改为 `/plugins/kb.cart/api/...`，语义不变

### 3.2 跨表 JOIN 改造
- 候选查询 / 自匹配：原 SQL JOIN `files` → `ctx.library.query()` 取候选 → 插件内 `score_file()` 打分
- 导出：`effective_path` 经 `ctx.library.path_of(id)` 补齐
- `/api/projects` 的 `cart_count` 改读插件 db

### 3.3 `audio_meta.py`
- 版权报告（L255-312）原读主库 cart → 改为 HTTP 调 `/plugins/kb.cart/api/export`
- 本体不直接碰插件库

## 4. 前端迁移清单
- 删 `index.html` 购物车 CSS（含遗留抽屉死样式）、HTML（`#cartPage` / `#maskProj`）、JS（L3443-3906）、事件绑定（L2007 / L2792-2805 等）
- 保留 `#pluginTools` 容器，按钮由宿主按 manifest 注入
- `ui/app.js` 通过 postMessage 用宿主能力：`toast` / `safePlay` / `revealPath` / `spec`（FFT 在主程序算，数据回传后本地绘制）

## 5. 数据清理（主库 cart/projects 为测试数据，直接丢弃）

### 5.1 步骤
1. 备份主库 → `library.db.bak_CARTDROP_<ts>`
2. dry-run：打印待删表名与行数，不写
3. 删主库 `cart` / `projects` 表
4. 主库 `pragma integrity_check` = ok
5. 插件 `cart.db` 由 `migrations/001.sql` 新建空表
6. 回滚命令写入验收报告

### 5.2 回滚
```
copy /Y library.db.bak_CARTDROP_<ts> library.db
```

## 6. 验收判据
- `dev_check.py --full` 全绿；新增契约：workspace 宿主 / 插件 manifest / 插件包结构 / 本体无 cart 业务代码
- 插件功能实测：12 个 API、整页工作台、候选、导出、播放桥接、频谱桥接
- 数据清理实测：主库 cart/projects 已删、integrity ok、回滚命令可执行
- `build_app.py` 打包 + `--selftest --quiet` + 启动冒烟

## 7. 风险
- iframe 内试听/频谱依赖桥接，播放态同步需实测确认
- 主库删表后旧版本 exe 无法读取购物车（已确认是测试数据，可接受）
- 插件未安装/损坏时，购物车入口不显示，主程序其余功能不受影响

## 8. 账本
- 缺陷记录 / 验收报告 / delta-spec：执行阶段落 `dev_reports/`
