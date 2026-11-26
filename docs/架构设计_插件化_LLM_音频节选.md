# 架构设计：购物车插件化 · LLM 接入 · 音频节选导出

> 状态：**待确认，未动手**。本文只描述方案、接口契约、分期与验收，不含实现。
> 前置结论来自 `docs/购物车链路可行性分析.md`（实测数据）。

---

## 一、目标与边界

要解决三件事：

1. **购物车从本体剥离为插件**——它可以独立演进（尤其要接 LLM），不拖累曲库主程序；停用插件后，曲库扫描/播放/标签完全不受影响。
2. **宿主提供统一的 OpenAI 协议 LLM 接入**——不是购物车私有能力，标签翻译、描述润色、版权摘要都能复用。
3. **音频节选导出**——从素材里截一段导出，支持手动选区，也支持清单批量出"样片包"。

不做的：

- 不做在线多用户/账号体系（仍是本机单人应用）。
- 不把插件做成可安装第三方包的市场（先只做官方内置插件目录）。
- 不让 LLM 直接改写人工确认过的数据（一律走"建议 → 采纳"）。

---

## 二、总体架构

三层：**宿主（曲库内核）** / **插件（购物车）** / **外部 LLM 服务**。

关键原则：

- 插件只能通过宿主 SDK 读曲库，**不允许直接连 `library.db`**；插件自己的数据放在自己的库里。
- 插件 UI 独立成页（iframe），样式不污染宿主；宿主通过 postMessage 注入主题变量。
- LLM 由宿主统一代理，插件不持有 API Key。

---

## 三、插件规范

### 3.1 目录结构

```
本地曲库_App/
├─ 本地曲库.exe
├─ data/                    宿主数据（library.db、config.json）
└─ plugins/
   └─ cart/
      ├─ manifest.json      元信息 + 权限
      ├─ plugin.py          注册路由、生命周期
      ├─ cart.db            插件私有库（项目/购物车/导出记录）
      ├─ lists/             清单模板（原 lists/ 迁入）
      └─ web/
         ├─ index.html      插件页面（iframe 加载）
         ├─ cart.js
         └─ theme.css
```

### 3.2 manifest.json

```json
{
  "id": "cart",
  "name": "购物车 / 清单",
  "version": "1.0.0",
  "apiVersion": 1,
  "entry": "plugin.py",
  "web": "web/index.html",
  "slot": "topbar",
  "icon": "cart",
  "permissions": ["library.read", "llm.call", "fs.write"],
  "minHost": "1.6.0"
}
```

- `slot`：宿主把它挂在顶栏还是侧栏（当前是顶栏按钮）。
- `permissions`：声明式，宿主加载时校验；`library.write`（如需要改标签）默认不给。
- `apiVersion`：宿主 SDK 版本，不匹配时插件显示"需更新宿主"，但**不影响宿主启动**。

### 3.3 宿主 SDK（插件能调到的能力）

```python
host.library.query(keyword=..., category=..., limit=...)  # 返回精简 dict
host.library.get(file_id)                                  # 单条详情（含 duration/license）
host.library.path_of(file_id)                              # 解析绝对路径
host.files.write_bytes(path, data)                         # 受 fs.write 权限约束
host.config.get(plugin_id) / .set(plugin_id, dict)
host.jobs.create(name) -> job  # 复用现有 JOB 机制做进度
host.events.on("scan_finished", cb)  # 扫描完成后刷新候选
host.llm.chat(messages, **opts)    # 见第六节
host.log.info/warn/error
```

所有调用都包了异常隔离：插件抛错只让该插件降级，宿主返回 500 + 前端 toast，不白屏。

### 3.4 路由与静态资源

- 插件 API：`/api/plugins/cart/<path>` → 交给 `plugin.py` 的 `route(handler, method, path, query, body)`
- 插件页面：`/plugins/cart/*` → 插件 `web/` 目录（禁止 `..` 越权）
- 宿主启动时扫描 `plugins/*/manifest.json`，坏插件跳过并记日志；`config.json` 里 `plugins.disabled` 可停用。

### 3.5 前端集成

- 顶栏按钮 `购物车` 改为"插件入口"：未启用时不显示。
- 点击打开全屏 iframe 遮罩（`/plugins/cart/index.html?embed=1`），宿主把 `--bg/--ink/--gold` 等 CSS 变量 postMessage 给 iframe，保证皮肤一致。
- iframe 内需要"打开项目目录""复制路径"等系统动作 → postMessage 请求宿主执行（宿主有 `open_path` 能力）。
- 关闭 iframe 即卸载，不残留状态；插件页自己用 `localStorage` 记住上次项目。

---

## 四、购物车拆分清单（现有功能归属）

| 现有能力 | 归属 | 说明 |
|---|---|---|
| `projects` / `cart` 表 | → 插件 | 迁到 `cart.db`，主库只留只读备份 |
| 清单模板 `lists/*.json` | → 插件 | 迁到 `plugins/cart/lists/` |
| 自匹配 `auto_match/score_file/item_tokens` | → 插件 | 逻辑整体搬，输入改为 SDK 查询 |
| 候选列表 `/api/cart/candidates` | → 插件 | 分页/筛选不变 |
| 沿用上一条 `annotate_reuse` | → 插件 | 纯逻辑，无宿主依赖 |
| 复制到项目目录 `/api/cart/copy_to_project` | → 插件 | 用 `host.files.write_bytes` |
| 清单工作台整页 UI（`#cartPage`，约 500 行 JS） | → 插件 | 换成 iframe 页面 |
| 顶栏购物车角标 `cartN` | 宿主保留一个"数字" | 插件通过 postMessage 上报数量 |
| 曲库列表里的 `+` 加入购物车 | 宿主按钮 → 事件 | 点 `+` 时宿主 postMessage 给插件 |
| 文件/扫描/播放/标签/版权 | 留在宿主 | — |

---

## 五、数据迁移

1. 宿主启动检测 `plugins/cart/cart.db` 是否存在；不存在则创建并**拷贝**（不移动）`projects`、`cart` 两张表的全部数据。
2. 迁移后主库的两张表保留但标记 deprecated，读取路径全部切到插件；确认无问题后由用户手动清理（不自动删）。
3. 迁移要幂等：插件库里记 `migrated_from_host_at`，重复启动不重复导入。
4. 当前实测数据量很小（1 个项目 / 58 行购物车），迁移零风险。

跨库查询策略：插件库 `ATTACH library.db AS lib` 只读，按 `file_id` 精确取行；不做跨库 JOIN 大查询（避免索引失效）。

---

## 六、LLM 接入（宿主级）

### 6.1 配置项

| 字段 | 默认 | 说明 |
|---|---|---|
| `base_url` | `https://api.openai.com/v1` | 兼容任何 OpenAI 协议端点 |
| `api_key` | 空 | **DPAPI 加密后**存 config（Windows 当前用户绑定） |
| `model` | 空 | 如 `gpt-4o-mini` / `deepseek-chat` / `qwen2.5-72b-instruct` |
| `temperature` | 0.3 | 结构化输出建议低温 |
| `max_tokens` | 2048 | 单次上限 |
| `timeout` | 60s | 超时即失败，不无限等 |
| `extra_headers` | {} | 少数厂商要求额外 header |
| `proxy` | 空 | 走系统代理或显式配置 |

兼容性：任何提供 `/chat/completions` 的服务都能用——OpenAI、DeepSeek、通义（compatible-mode）、Moonshot、智谱、硅基流动、Ollama（`/v1`）、vLLM、LM Studio、One-API。**不依赖 function calling / tools**，因为各家支持度不一。

### 6.2 接口

```
GET  /api/llm/config          → 返回配置（api_key 脱敏为 sk-***abc）
POST /api/llm/config          → 保存（空字符串表示不修改 key）
POST /api/llm/test            → 发一条 8 token 的请求，返回 {ok, model, latency_ms, error}
GET  /api/llm/models          → 尽力 GET /models，失败则返回内置候选
POST /api/llm/chat            → {messages, temperature?, max_tokens?, json?} → {content, usage, latency_ms}
GET  /api/llm/chat/stream     → SSE 透传（插件页面可直接 EventSource 消费）
```

### 6.3 安全与隐私（必须做到）

- API Key 用 `CryptProtectData`（ctypes 直接调，无新依赖）加密，绑定当前 Windows 用户；config 泄露也不等于 key 泄露。
- 日志只记 `base_url` 与 `model`，绝不记 key 与完整 prompt（可选开启"调试留存"，默认关）。
- 发给模型的内容**脱敏**：只发文件名、描述、时长、格式；**不发绝对路径**（路径可能含项目名/客户名）。
- 首次保存外部 `base_url` 时明确提示："素材描述将发送到 xxx"，需勾选确认。
- 本地模型（127.0.0.1）不弹提示。

### 6.4 错误处理

| 情况 | 表现 |
|---|---|
| 401 / 403 | "API Key 无效或无权限"，指向配置页 |
| 404 / 400 model 不存在 | "模型名不正确"，给 /models 列表 |
| 429 | 展示重试等待，自动退避重试 2 次 |
| 超时/网络 | "无法连接 xxx"，提示检查 base_url 或代理 |
| 返回非 JSON（要求 JSON 时） | 走"修复重试"：把错误信息回传一次，仍失败则标红进人工 |

---

## 七、LLM 在购物车插件里的四个用途

### 7.1 文本 → 采购清单（核心）

输入：小说章节 / 剧本 / 分镜 / 需求文档（txt、md、docx、xlsx 单元格）。

流程：

1. **切块**：按场次标题或空行切，单块 ≤ 3000 字（避免超上下文、避免长输出质量下降）。
2. **抽取**：每块输出严格 JSON：
   ```json
   {"items":[{"scene":"一·告别","category":"BGM","description":"开场钢琴+弦乐铺底",
              "keywords":"cinematic piano ambient","est_duration":20,
              "quote":"原文依据片段","confidence":0.8}]}
   ```
3. **补词**：第二轮单独为每条生成英文检索词（拆开做，命中率明显高于一次出全部字段）。
4. **校验**：JSON 解析 → 字段白名单 → 类别枚举 → 时长数值范围；不合法的进"待修"列表。
5. **待确认区**：与现有清单做 diff（新增/修改/删除），逐条"采纳 / 忽略 / 改完再采纳"。
6. **落库**：只落已采纳的；`source='llm'`，保留 `quote` 作为溯源依据。

> 关键原则：**LLM 产出永不直接进购物车**。这与我此前实测的结论一致——自动结果"错得不会报警"，必须有人看一眼。

### 7.2 候选重排（rerank）

把每条需求的 top5 候选（**只发文件名+描述+时长+格式**）交给模型，返回排序与一句理由。成本很低（每条 ~500 token），但能明显改善"关键词命中但语义不对"的情况。

### 7.3 沿用建议（去重）

同一场次下描述高度相似的条目，建议标 `reuse_prev`（沿用上一条），减少重复采购。LLM 只给建议，采纳后写 `reuse_prev=1`。

### 7.4 清单体检

时间轴重叠、类别与编号前缀不匹配、时长缺失、英文词为空、同一素材被多条占用 → 生成一份"体检报告"，点条目可直达。

### 7.5 成本与性能（量级估算）

57 条清单，抽取 + 补词两轮 ≈ 6–10 万 token；用中低位价模型成本在可忽略范围。一次生成耗时取决于服务商，需要进度条 + 可取消（复用现有 `JOB` 机制）。

---

## 八、音频节选导出

### 8.1 三条技术路线（实测约束下）

素材库实测：MP3 18,337 条（50.4 GB）、WAV 17,968 条（40.3 GB）、WMA 3,218、MP4 417、FLAC/M4A/OGG/AIFF 等 ~280。本机**没有 ffmpeg**，环境也没有 soundfile/pydub/numpy。

| 路线 | 覆盖 | 新增依赖 | 精度 | 代价 |
|---|---|---|---|---|
| A. 后端 stdlib `wave` | 仅 PCM WAV（45%） | 无 | 采样点级精确、无损 | 只覆盖一半素材 |
| B. 后端 ffmpeg | 全格式 | `ffmpeg.exe` ~80 MB | MP3 需重编码，帧边界 ~26ms | 安装包从 22 MB 涨到 ~100 MB |
| C. 前端 `decodeAudioData` + 后端落盘 | Edge 能解的所有格式（mp3/wav/m4a/flac…） | 无 | 精确到采样点 | 需整段解码（大文件慢/吃内存），输出统一 WAV |

**现有能力已具备 C 的前半段**：播放器画真实频谱就是 `decodeAudioData` 解出来的，还带缓存与 15s 超时。

**推荐：A + C 混合，B 作为可选增强**

- 目标文件是 WAV → 走 A，无损、瞬时、不占内存。
- 其他格式 → 走 C，前端解码裁好，POST PCM 给后端写 WAV；超过阈值（如源文件 > 60 MB 或时长 > 20 分钟）提示"建议安装 ffmpeg 或改用 WAV 源"。
- 用户在设置里指定 `ffmpeg.exe` 路径则自动切到 B，可输出 MP3（体积小，适合发客户试听）。

### 8.2 功能定义

**单条节选**

- 入口：播放器波形条拖选 / 列表右键"截取片段" / 快捷键 `I` `O` 设入点出点。
- 选区可视化：波形上高亮，可拖动两端，显示 `0:12.35 – 0:18.02（5.67s）`。
- 试听：选区循环播放（不影响原播放进度）。
- 导出对话框：格式（WAV / MP3需 ffmpeg）、采样率、声道、**淡入淡出 10–30ms**（默认 15ms，避免爆音）、增益（原样/归一化到 -3dB）、输出目录、文件名模板。
- 命名默认：`{编号}_{起}-{止}.wav`（如 `B1_0-12_0-18.wav`），支持模板变量 `{name}{code}{start}{end}{dur}`。
- 记录：写入 `clip_exports` 表（file_id、区间、格式、输出路径、时间），可"再次导出/打开所在目录"。

**批量样片包（这个可能更实用）**

- 从购物车/收藏/当前筛选结果，每首截取固定时长（如 15s，从 1/3 处起，可配），批量导出成 `样片包/` 目录，附一份 `试听清单.csv`（编号、文件名、原曲、区间、版权）。
- 典型用途：给导演/客户一次性试听，而不暴露整段素材；也方便采购前比对。

### 8.3 边界与风险

- **播放中导出**：不阻塞播放，导出走后台任务，右下角进度条。
- **失联素材**（`missing=1`）：禁用导出并提示"源文件不在了"。
- **MP3 精度**：向用户标明"MP3 硬切会有 ~26ms 误差，已自动对齐到帧边界"，避免拿去做精确对位。
- **磁盘**：批量导出前预估总大小（按时长×码率），超过阈值提示。
- **权限**：写入非项目目录时二次确认。

---

## 九、分期与验收

| 期 | 内容 | 验收 |
|---|---|---|
| P0 | 宿主插件框架（manifest、路由分发、iframe 容器、SDK 骨架、数据迁移） | 停用插件后宿主功能 100% 正常；启用后购物车入口可用；老数据 58 行完整迁入 |
| P1 | 购物车功能整体搬迁（行为等价） | 载入 `handong_2026.json` 得 57 条；自匹配/候选/沿用/复制/导出与现在一致 |
| P2 | LLM 配置 + 测试 + 代理 + 密钥加密 | `/api/llm/test` 对 3 家服务（OpenAI 兼容 / DeepSeek / Ollama 本地）均能连通 |
| P3 | LLM 生成清单（抽取 → 补词 → 待确认 → 落库） | 用一段真实剧本生成 ≥10 条需求，人工采纳后清单可正常载入；JSON 失败能自动修复一次 |
| P4 | 音频节选（A 路线 WAV → C 路线兜底 → 批量样片包） | WAV 截取与源文件逐采样一致；MP3 截取可播放、时长误差 < 50ms |
| P5 | 打磨（rerank、沿用建议、体检、ffmpeg 可选接入） | 按需 |

---

## 十、需要你拍板的决策点

1. **插件 UI 用 iframe 还是并入主页面？** 推荐 iframe（隔离干净、可独立改），代价是主题要注入、跨窗口通信用 postMessage。
2. **安装包要不要带 ffmpeg？** 不带 = 22 MB，MP3 只能靠前端解码出 WAV；带 = ~100 MB，能直接出 MP3。
3. **LLM 默认走哪家？** 需要你提供 base_url + model 偏好（Key 你自己在设置里填，我不会写进代码）。
4. **节选默认输出 WAV 还是 MP3？** WAV 无损但大（6 秒≈1 MB），MP3 需 ffmpeg。
5. **批量样片包要不要做在 P4？** 它依赖清单已成型，晚于单条节选更稳妥。

---

## 十一、风险清单

| 风险 | 影响 | 应对 |
|---|---|---|
| 插件化改造面大（`server.py` 路由 + 2.9k 行前端） | 回归风险 | 先搬逻辑再搬 UI；P1 用现有 57 条清单做等价性回归 |
| 双库跨库查询 | 性能/一致性 | 只按 id 精确查，不做 JOIN；宿主对文件表有唯一写入权 |
| LLM 输出不稳定 | 脏数据进库 | 严格 schema + 修复重试 + 待确认闸门 |
| 大文件前端解码 | 卡顿/内存 | 阈值 + 提示 + 后台任务 |
| 密钥泄露 | 安全事故 | DPAPI 加密 + 日志脱敏 + 路径不出本机 |
| 插件崩溃 | 影响主程序 | 路由级 try/except + 熔断，插件页独立进程视图隔离 |

---

## 附：与现有实现的对应关系

- 插件要搬的代码：`server.py` 中 `list_templates/get_template/item_tokens/score_file/auto_match/row_dict/annotate_reuse` 与 `/api/cart*`、`/api/projects*` 共约 380 行；`index.html` 中清单工作台约 500 行 JS。
- 宿主需新增：插件管理器（~200 行）、LLM 代理（~150 行）、静态路由前缀、iframe 容器（~80 行）。
- 节选功能：新增 `clip.py`（WAV 裁剪 ~120 行 / 前端解码链路 ~150 行 JS）。
