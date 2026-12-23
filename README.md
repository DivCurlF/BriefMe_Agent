# 🏭 BriefMe · 多场景数据统计助手

![BriefMe 界面预览](docs/images/briefme-ui.png)

## 📖 项目简介

BriefMe 是一个为工业现场量身定制的数据统计交互智能体。
它本身**不持久化存储任何业务数据**，而是通过解析用户的自然语言指令，智能路由并调用对应的现场业务系统 API 实时取数。数据经过本地核心算法层清洗与计算后，自动生成并交付标准化的 Excel 报表、PPT 汇报以及异常监控图片。

## 🚀 快速开始

### 环境要求

- Python 3.12+
- 可访问对应业务系统的现场网络或 VPN
- 一个 OpenAI 兼容的大模型 API Key
- **腾讯文档自动上传依赖 Microsoft Edge 与 Excel**：现有腾讯文档自动上传、双表回读验收与周报高清截图功能（永锋烧结矿、镔鑫废钢检判）**均基于 Microsoft Edge 浏览器（Playwright `channel="msedge"`）和本地标准 Excel（`.xlsx`）文件实现**。使用其他替代浏览器（如 Chrome、Firefox）或其他办公套件（如 WPS、LibreOffice）编辑/打开表格时，是否能够正常兼容**尚未验证，不确定可行**。

### 安装与启动

```bash
git clone -b master https://github.com/LAWSSSS/BriefMe_Agent.git
cd BriefMe_Agent

python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

复制环境变量模板并填写本机配置：

```bash
# Windows PowerShell
Copy-Item .env.example .env

# macOS / Linux
cp .env.example .env
```

至少需要配置 `DEEPSEEK_API_KEY`。现场业务站点账号密码可通过页面顶部「**账号密码**」统一管理（也兼容 `.env` 兜底）；各现场地址、腾讯文档 ID、Token 和 SCP 参数通过 `.env` 注入。

```bash
python app.py
```

默认访问地址：`http://127.0.0.1:7860`

> `.env`、`.venv`、下载产物、日志和历史记录均已被 `.gitignore` 排除，不应提交到仓库。

### 🔐 本地账号密码管理（凭据系统）

BriefMe 提供独立的本机凭据管理模块（`agent/credentials.py`），无需在 `.env` 中明文维护全部现场账号密码：

- **集中管理范围**：页面顶部「**账号密码**」弹窗支持管理 8 个业务系统登录——赛迪废钢（镔鑫）、用友智能判级（镔鑫）、盛隆废钢、永锋废钢检判、永锋打包带、永锋烧结矿分析、永锋烧结矿视觉、金睛视觉 AI 平台。（VPN、大模型 API Key、腾讯文档 ID 与 SSH 参数仍由 `.env` 管理。）
- **本地加密保存**：勾选「自动保存密码」时，凭证写入当前用户目录 `~/.briefme/credentials.json`（不入库、不写 `.env`）；Windows 使用系统级 **DPAPI** 加密密码，非 Windows 使用 `0600` 权限保存。
- **单次会话临时凭证**：未勾选「自动保存密码」时，仅在当前执行上下文内存中生效，任务结束自动释放，不落盘。
- **读取优先级**：`当次会话临时凭证 > 本地加密凭证 > .env / 内置默认兜底`。
- **真实验证与失效重登**：保存前可直连目标系统验证账号密码（用友走无头 Edge 真实验证）；执行任务若遇 401/403 或密码过期，会自动清除本地失效密码、保留账号名预填并重新弹出登录框，验证通过后自动续跑挂起任务。

## 🛠️ 技术栈与依赖

* **核心语言**: Python 3.12+
* **前端交互**: `gradio` (构建 Web UI 界面)
* **大语言模型**: DeepSeek（`DEEPSEEK_API_KEY`，OpenAI 兼容接口；负责自然语言理解与 Function Calling）
* **网络请求**: `httpx` (对接各类现场专网 API)
* **对象存储直传**: `boto3` (永锋数据集上传金睛平台 MinIO，AWS SigV4)
* **自动化办公**: `openpyxl` (生成数据核对表), `python-pptx` (生成自动化汇报 PPT), `tencent docs upload` (生成报表后自动上传腾讯文档在线表格)
* **质量保证**: `pytest`, `flake8` (自动化测试与静态检查)

---

## 🏭 接入场景与核心业务规则

本项目严禁跨场景复用业务逻辑，各现场规则完全独立：

### 1. 永锋钢铁

永锋专网同时承载三块能力，**不要互相抢路由**：打包带钢卷、烧结矿颗粒度、废钢检判原图。顶部灯探测打包带地址，检判原图走同一 VPN。

#### 1.1 烧结矿颗粒度 📦
* **功能**：生成人工筛分 vs 视觉准确率报表，按日对齐并计算各粒径误差 / MAE，导出 Excel 结果，并可自动上传到腾讯文档在线表格。
* **数据规则**：人工数据按 `inspectResult=Y` 保留；视觉 1# / 2# 对应指定站点与页面路径，取 `(T-4h, T]` 的视觉窗口后计算均值。
* **输出目录**：JSON 中间结果写入 `agent/yongfeng/output/`，Excel 报表默认输出到 `downloads/yongfeng/`。
* **网络前置**：需连接永锋专网并保证视觉 / 人工系统可访问。

**腾讯文档正式表**

在本机 `.env` 中填写 `YONGFENG_SHEET_ID` 后重启应用。只填链接中 `/sheet/` 与 `?` 之间的文档 ID。未配置时仍可生成本地报表。请勿将实际地址、账号、密码或令牌提交到仓库。

在生成烧结矿报表的指令中加上「并上传」即可同步到指定的正式表。同步前会导出完整备份，随后向两张主表追加新记录，并按差异更新两张当期副表。备份、续传记录和尾行缓存按文档隔离。极速同步期间请暂停使用剪贴板。

> **环境限制**：该自动上传与副表截图链路基于 **Microsoft Edge** 和标准 **Excel（`.xlsx`）** 验证实现，不确定其他替代浏览器或办公软件是否可行。

#### 1.2 检判原图下载（只走 srape-steel，不走盛隆 3000）

从 `http://vision.lg.china-yongfeng.com/srape-steel` 拉「智能判级照片」原图，按日、按车立刻写到本机。指令必须带【永锋】。**左侧「图像保存路径」必填**，例如 `/Users/你的用户名/Desktop/永锋图像`。不要把烧结矿报表、打包带异常图、盛隆 3000 混进这条链路。照片 URL 里的 MinIO `origin` 只是原图 HTTP 源，下载 API 仍是 srape-steel。

* **料型命名**：按人工「废钢主料型」落盘；2026-12 起支持新料型「轻薄料」（接口 code=7），图片英文名为 `qingboliao`。
* **目录**（车次文件夹带当天日期；默认同车牌不加 `_N`，仅第二辆同车牌同料型才加）：

```text
<保存路径>/
  download_progress.log
  YYYY-MM-DD/
    YYYY-MM-DD_车牌_重废1/
      20260901_zhongfei1_1_1_1.jpg
    datasets/
      废钢分类数据集.zip
      废钢杂质数据集.zip          # 分类包副本，供杂质分割入口
      重废1_实例分割数据集.zip
      重废1_边缘分割数据集.zip
```

* **规则**：
  * 单日 / `A 到 B` / 顿号枚举；顿号**不补中间天**。文中无 `YYYY-MM-DD` 时，「昨天/昨日」「近 7 天/近一周」按手册展开（近 7 天不含今天）。
  * 已有非空 JPEG 跳过，可续传。0 车当天不建空 `datasets/`。
  * 每天下完后 scp 到  
    `cisdi@10.233.224.206:/mnt/data01/embedded/projects/wangyutai/yf_feigang/test_images_full_car/<日期>/`  
    只拷车次文件夹，不拷 `datasets/`，**禁止写入盛隆 `sl_feigang`**。scp 失败只记总结，**不中断下载**。
  * 自动打「废钢分类数据集」并复制「废钢杂质数据集」；实例/边缘包按主料型打。**废钢多标签分类数据集不会自动打**。
* **页面用法**（「永锋钢铁 → 检判原图上传下载」）：
  * `下载 2026-09-01 的【永锋】检判原图`
  * `下载 2026-08-31 到 2026-09-01 的【永锋】检判原图`
  * `下载 2026-08-31、2026-09-01 的【永锋】检判原图`
  * `上传 2026-09-01 的【永锋】数据集`（见 1.3，同一栏目的上传指令）
  * `确认打包保存目录下已筛完的【永锋】废钢多标签分类数据集`
* **CLI**（不要占用烧结矿入口 `python -m agent.yongfeng`）：

```bash
python -m agent.yongfeng.downloader --start 2026-09-01 --end 2026-09-01 --output /Users/你的用户名/Desktop/永锋图像
```

#### 1.3 永锋数据集上传（金睛平台，单独指令）

把下载产物 `<保存路径>/<日期>/datasets/` 里的 zip 上传到赛信金睛视觉AI开发平台
（`http://pre-athena-mv.cisdigital.cn`，namespace=1）的永锋系列数据集
（「永锋-」前缀入口 +「永锋废钢杂质分割」）。
**由单独的上传指令触发**，下载结束不会自动上传。左侧「图像保存路径」须与下载时同一目录。

* **匹配规则**（zip 文件名前缀对上即可）：
  * `废钢分类数据集.zip` → `永锋-废钢分类`；`废钢杂质数据集.zip`（分类包副本）→ `永锋废钢杂质分割`（id=28392）；`重废1_*.zip` → `永锋-重废1`；
    `统料_*.zip` → `永锋-统料`；`统料1_*.zip` → `永锋-统料1`，以此类推；
    `轻薄料_*.zip` → `永锋-轻薄料`（固定 id=28842；`重废3`/`统料1`/`统料2` 同步使用固定 id 并于上传前校验名称与 namespace）。
  * 本地打包若用全角罗马数字（`重废Ⅰ` / `统料Ⅱ`），上传前会归一成半角
    `1/2/3`，与平台数据集名对齐。
  * 同料型的**实例分割包和边缘分割包内容相同，只传一个**（优先实例分割包）。
  * `平均料型_*.zip` 平台没有对应数据集，**计划阶段直接跳过**。
  * **空文件 / 损坏或伪后缀 zip** 计划阶段跳过，不占入口。
  * 上传前逐个调平台搜索接口核对数据集存在，防止平台改名后传错地方。
* **导入方式**：**只用无标注模式**（不传 `annotation_format`）；
  **手动导入**——程序先把 zip 直传平台 MinIO，再显式创建导入任务并等待完成，
  不用自动导入。
* **失败处理（两轮制）**：多日一次编排（跨日共用入口锁）。首轮某个 zip
  传不上（网络失败 / 导入任务超时 / 入口被占）先暂存，不打断其他入口；
  全部日期传完后**统一重试一次**。重试前重查平台任务：
  * 自己超时的任务已成功 → 补记成功，不重传；
  * 自己的任务仍在跑 → **只终止本程序管辖入口**（「永锋-」前缀 +「永锋废钢杂质分割」）上、自己建的任务，再重传；
  * 别人会话留下的在跑任务 → **不 stop、不抢入口**，本轮记失败，稍后重发即可。
  登录与平台 API 对 502/503/504、网络抖动会有限次退避重试。
* **直传卡死监督**：MinIO 直传有概率卡死，单个 zip 超过
  `upload_timeout`（默认 5 分钟）就终止该上传（abort + 短读超时），
  先传其他 zip，全部传完后统一重试。
* **平台并发约束**：同一数据集入口一次只能上传/导入一个压缩包，
  同时多个会中断之前的；不同入口互不影响。程序全程串行；上传前还会查
  该入口有没有在跑任务，有就暂存到最后统一重试。
* **防重复导入**：平台不去重（重复导入会叠图）。
  * 每次成功导入记进该日 `<日期>/datasets/uploaded.txt`（**只按文件名**去重）；
  * 建任务后先写 `upload_pending.txt`：若 wait 超时/进程中断，下次重查平台，
    已成功则补记 `uploaded.txt` 并跳过，避免叠图；
  * 重发同一指令时已成功的 zip 自动跳过；删掉对应 `uploaded.txt` 行/文件可强制重传。
* **凭据**：`config/settings.py` 的 `YongfengDatasetUploadConfig`
  （可用 `.env` 的 `YONGFENG_UPLOAD_*` 覆盖）。
* **页面用法**（「永锋钢铁 → 检判原图上传下载」）：
  * `上传 2026-09-01 的【永锋】数据集`
  * `上传 2026-08-31、2026-09-01 的【永锋】数据集`
  * `上传 2026-08-01到2026-10-27 的【永锋】数据集`
  * 「下载并上传」这类混合指令先走下载，下完再单独发上传指令。

### 2. 镔鑫钢铁 · 废钢检判 ♻️
* **功能**：生成单日/区间文本汇总、报表与周报（`inlet` / `outlet` 统计表 + `周报.txt`），下载错判图，**自动生成包含趋势图与 KPI 的汇报 PPT**，并支持将统计表自动同步至腾讯文档双表且自动生成周报高清截图。
* **业务规则**：主料型为“杂摸 / 中废”的不计入主料准确率（不写入 `inlet`，保留在 `outlet` 对应行及「整体」汇总中）；AI 视觉报“重废”与人工报“重废1/2/3”视为一致。

**腾讯文档正式表自动上传与周报截图**

* 在本机 `.env` 中配置 `BINXIN_SCRAP_SHEET_ID`（仅填链接中 `/sheet/` 与 `?` 之间的文档 ID，不可与永锋共用）后重启应用；未配置时仍可生成本地统计表与周报。请勿将正式文档 ID、账号或密码提交到仓库。
* 在指令中包含「并上传」（如快捷指令「近 7 天废钢检判统计表+周报」）即可触发双表自动同步：
  * 本地 `inlet`（21 列）自动对齐写入 `每日项目群发送表格`（A–W 列，跳过并保持隐藏列 M、S 为空），延续 A 列序号公式与按日合并格式；
  * 本地 `outlet`（9 行）自动追加写入 `10月份统计表格镔鑫格式` 新一期并递增期号；
  * 双表验收通过后，自动按日期范围及 4 类主料型（全量、精炉料一/二/三、重废；无车次的料型自动跳过）截取最多 5 张 2× 高清 PNG，并在 localhost 聊天卡片与输出中心「图片」页展示（支持一键复制文案与图片）。
* **环境限制**：自动上传与高清截图功能**基于 Microsoft Edge 浏览器和标准 Excel（`.xlsx`）实现**，不确定其他替代浏览器或办公软件（如 WPS、LibreOffice 等）是否可行；用友取数存在失败日期时会自动暂停上传，避免写入残缺数据。

### 3. 盛隆钢铁 · 废钢检判 ⚙️（重点）

盛隆有两套独立能力：**检判统计出表**，以及 **3000 网站智能判级原图下载**。都只走 `http://172.16.16.101:3000/`，必须先连盛隆专网。页面顶部「盛隆 VPN」变绿后再操作。指令里必须带【盛隆】，否则会和镔鑫废钢混淆。

#### 3.1 检判统计

* **功能**：单日文本汇总、单周期 Excel、多周期普通主表、重废 1/2/3 归一化主表。
* **统计口径**：
  * 主料正确 = 料型名字一致 **且** 占比差异 **&lt; 11%**（10.xx% 算对，刚好 11% 不算）。并列主料时，任一料型命中且差异 &lt; 11% 即算对。
  * 扣杂符合 = `0.5 ≤ AI/人工 ≤ 1.5` **或** `|AI−人工| &lt; 0.151 吨`（未到 151kg 算对）。
  * 「近 7 天 / 近一周」= **昨天往前共 7 个自然日**（含昨天、不含今天）。
  * **黑名单**：施宏波、冉星明、周倩、王宇泰、王重阳不参与人工合并；剔除后无人，则该车人工视为缺失，不进识别率/扣杂分母。
  * **单位防御**：人工扣重 &gt; 10 吨视为按 kg 录入忘换算，自动 `/1000` 转吨。
  * **重废归一化主表**：准确率只看重废 1/2/3；人工完全没有这三类的车次不进准确率分母。Sheet1 每周期 17 行，不再写环比列。
* **页面用法**（左侧选「盛隆钢铁 → 废钢检判」，点指令填入后回车）：
  * `发 2026-04-28 的【盛隆】废钢检判情况`
  * `导出 2026-04-23 到 2026-04-29 的【盛隆】废钢检判报表`
  * `生成【盛隆】主表，把这两个周期累积到一个 xlsx：2026-04-14 至 2026-04-22、2026-04-23 至 2026-04-29`
  * `生成【盛隆】重废1/2/3归一化准确率主表，把这几个周期累积到一个 xlsx：...`
* **产出**：`downloads/shenglong/<日期或区间>/`、`downloads/shenglong/master/`

#### 3.2 检判原图下载（只走 3000，不走 MinIO）

从 3000「智能判级照片」按日、按车立刻写到本机。**左侧「图像保存路径」必填**，例如 `/Users/你的用户名/Desktop/盛隆图像`。

* **目录**（每个车次文件夹都带当天日期）：

```text
<保存路径>/
  download_progress.log
  YYYY-MM-DD/
    YYYY-MM-DD_车牌_中废(40)、重废1(30).../
      2026_08_27_53_1_medium_40_..._1.jpg
    datasets/
      重废1_实例分割数据集.zip
      重废1_边缘分割数据集.zip
      平均料型_实例分割数据集.zip   # 主次料差 ≤15 个百分点时打这个
```

* **规则**：
  * 单日 / `A 到 B` 连续区间 / 顿号枚举多个日期都支持；顿号枚举**不补中间天**。
  * 已有非空文件跳过，可续传。旧文件夹没有日期前缀时，重跑会改成新名字，不重下。
  * 每天下完车次后，**原样 scp** 到推理测试机  
    `cisdi@10.180.34.16:/mnt/data01/embedded/projects/wangyutai/sl_feigang/test_images_full_car/<日期>/`  
    只拷车次文件夹，不拷 `datasets/`。scp 失败只记总结，**不中断下载**。
  * 实例/边缘分割包下载完自动打。**废钢多标签分类数据集不会自动打**：先按日期、按车次删不合格图，再点「确认打包多标签」。
* **页面用法**（「盛隆钢铁 → 检判原图下载」）：
  * `下载 2026-08-26 的【盛隆】检判原图`
  * `下载 2026-08-20 到 2026-08-26 的【盛隆】检判原图`
  * `下载 2026-08-01、2026-08-03、2026-08-05 的【盛隆】检判原图`
  * `确认打包保存目录下已筛完的【盛隆】废钢多标签分类数据集`

---

## 🚀 快速启动 (Quick Start)

### 1. 克隆项目与配置环境
强烈建议使用纯净的虚拟环境隔离依赖：
```bash
git clone https://github.com/LAWSSSS/BriefMe_Agent.git
cd BriefMe_Agent

# 创建并激活虚拟环境
python -m venv venv
source venv/bin/activate  # Windows 用户请使用 venv\Scripts\activate

# 安装核心依赖
pip install -r requirements.txt
pip install python-pptx
```

### 2. 配置密钥与网络联通性自检
**⚠️ 严禁将真实 Key 或密码硬编码写入代码库！**
启动前，请根据你当前使用的终端类型，临时设置环境变量：

本地也可把密钥写进项目根目录 `.env`（已加入 `.gitignore`，不要提交）：

```bash
DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"
```

或在终端临时设置：

```bash
# 【如果你使用 Windows CMD 命令提示符】
set DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"

# 【如果你使用 Windows PowerShell】
$env:DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"

# 【如果你使用 Mac / Linux / Git Bash】
export DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"
```
启动前，必须连接对应现场的专网 VPN。请通过浏览器访问以下地址验证连通性：

永锋打包带 / 永锋检判原图: http://vision.lg.china-yongfeng.com/packing-tape/  
（检判原图业务页：http://vision.lg.china-yongfeng.com/srape-steel ，同一张永锋专网）

镔鑫废钢: http://172.31.1.102:8081/fcs-web/

盛隆废钢: http://172.16.16.101:3000/

### 3. 启动交互界面
```bash
python app.py
```

终端输出 Running on local URL: http://127.0.0.1:7860 后，在浏览器中打开该地址即可开始对话。页面只监听本机，不对外分享。左侧提供快捷指令按钮，点击填入后按回车发送。

## 💻 命令行批量导出模式 (CLI)

不开页面也可以运行 CLI，适合后台批量导出或排查问题：

```bash
# 导出永锋烧结矿准确率报表
python tools/yongfeng_export.py --start 2026-05-15 00:00:00 --end 2026-05-21 23:59:59

# 导出镔鑫区间报表 (不带错判图)
python tools/scrap_export.py --start 2026-04-22 --end 2026-04-28 --no-images

# 导出盛隆单周期报表
python tools/shenglong_export.py --start 2026-04-23 --end 2026-04-29

# 导出盛隆多周期重废归一化主表 (+ 号表示前后两段日期合并为一个统计周期)
python tools/shenglong_master_export.py --heavy-normalized \
  2026-04-14:2026-04-22 \
  2026-04-23:2026-04-29 \
  2026-04-30:2026-05-06+ \
  2026-05-07:2026-05-13

# 下载永锋检判原图（须永锋 VPN；不要写成 python -m agent.yongfeng）
python -m agent.yongfeng.downloader --start 2026-09-01 --end 2026-09-01 \
  --output /Users/你的用户名/Desktop/永锋图像
```

## 📁 核心代码结构

```text
BriefMe_Agent/
├── app.py                         # Web UI 入口
├── .env.example                   # 环境变量模板（不含真实凭据）
├── requirements.txt               # 运行依赖
├── requirements-dev.txt           # 测试与静态检查依赖
├── config/settings.py             # 各场景 URL、阈值与凭据读取
├── agent/                         # Agent 核心逻辑层
│   ├── core.py                    # LLM 路由、工具调用分发
│   ├── credentials.py             # 本地加密账号密码库（DPAPI）与 8 站点登录校验
│   ├── tools.py                   # 给大模型看的 Function Calling Schema
│   ├── image_download_route.py    # 盛隆/永锋检判原图 Gradio 拦截（互斥）
│   ├── llm_client.py              # DeepSeek / OpenAI 兼容客户端
│   ├── data_fetcher.py            # 永锋打包带取数与异常处理
│   ├── tencent_docs/              # 腾讯文档共用 Edge 网格读写与剪贴板隔离层
│   ├── scrap/                     # 镔鑫废钢子包（含 sheet_sync/ 双表同步与周报截图）
│   ├── shenglong/                 # 盛隆废钢子包（统计 + 3000 原图）
│   └── yongfeng/                  # 永锋烧结矿 + 检判原图（scrap_* 独立，禁止 import 盛隆 dict）
│       ├── downloader.py          # srape-steel 原图按日按车下载
│       ├── scrap_client.py        # 登录 Cookie satoken；列表 current/size
│       ├── scrap_uploader.py      # datasets zip 上传金睛平台
│       ├── scrap_naming.py / scrap_packager.py / scrap_remote_sync.py
├── tools/                         # CLI 批量导出
├── tests/
├── docs/                          # 使用手册与界面截图
└── downloads/                     # 运行时生成，不入库
```

---

## ✨ 当前版本亮点

- 重构 Web UI 标题栏、快捷指令、对话区与输出中心。
- 加入统一的按钮悬浮、按压与短回弹动效。
- 支持流式展示 Agent 操作状态、终止对话和“对话已终止”提示。
- 输出中心提供产物、图片、日志三种视图。
- 下载任务按任务归档，显示进度、状态、大小、时间和所在文件夹。
- 下载路径、界面偏好与任务历史支持跨会话记忆。
- 完整保留永锋、镔鑫、盛隆三条业务链路及现有自动化测试。

提交前建议运行：

```bash
python -m compileall -q app.py agent config tools tests
python -m pytest -q
python -c "import app; app.build_ui(); print('UI OK')"
```

## 🧑‍💻 开发者交接与协同规范 (Git Workflow)

为了保证工业级代码的稳定，后续维护人员请遵守以下开发规范：

### 1. 核心铁律
* **业务隔离**：不同现场的数据结构不同，切勿生搬硬套。永锋检判原图不要 import 盛隆 `dict` / `ShenglongClient`，也不要写入 `sl_feigang`。
* **脱敏原则**：**严禁提交 `venv` 文件夹**，严禁提交真实 Token 或将 `downloads/` 里的客户真实报表 Push 到云端。

### 2. 测试驱动开发 (TDD)
任何涉及 **准确率计算、扣重口径、多周期合并逻辑、人员黑名单调整** 的代码变动，**必须**同步更新 `tests/` 目录下的测试用例。
提交代码前，必须在本地跑通验证命令：

```bash
# 运行全部业务逻辑断言 (必须全绿 PASSED)
python -m pytest tests/ -x --tb=short -q

# UI 构建冒烟测试
python -c "import app; app.build_ui(); print('UI OK')"
```

### 3. 标准化提交与自动合并流水线
本项目已配置 GitHub Actions 强管控，严禁在 `master` 分支直接修改代码。请遵循以下标准流转：

```bash
# 1. 获取最新主干代码
git checkout master
git pull origin master

# 2. 切出新分支进行开发 (不要直接在 master 上改代码)
git checkout -b fix-xxx-bug

# 3. 本地自测通过后，提交你的修改
git add .
git commit -m "feat/fix: 简要说明你的修改内容"

# 4. 推送到云端的对应分支
git push -u origin fix-xxx-bug
```

*推送到云端后，请在 GitHub 网页端发起 **Pull Request (PR)**。此时云端机器会自动进行测试，当流水线全部通过（变绿）后，系统将自动把你的代码安全合入主干。*

---

## 📚 文档

- [BriefMe 使用手册](docs/BriefMe使用手册.md)
