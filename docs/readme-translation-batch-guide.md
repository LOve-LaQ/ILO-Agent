# README 逐段中文翻译：批量作业交接文档

> 给「下一个对话里的助手」看。目标是**不调用翻译 API**，由助手亲自逐段翻译卡片 README 的正文与标题结构，
> 校验后写入 `readme_translations` 表；前端「开始学习」抽屉默认显示中文、可切回英文原文。
> 本文件只讲**怎么做**，进度以数据库 `status` 为准。

## 0. 一句话现状（每次开工前先看）

- 生产库（Docker 容器里的 Postgres）带 README 卡片 1041 篇。
- 原本中文 README 自动跳过（352 篇）；截至 2026-12-18：已翻译（当前版本）**564 篇**（试点 20 篇之外的旧批次 14 篇 + `pilot50` 批次 **50 篇** + `batch02` ~ `batch11` 各 **50 篇**全部完成，结果文件分别在 `backend/logs/readme_translate/results-pilot50-parts/`、`results-batch02-parts/` ~ `results-batch11-parts/`，其中 `batch09` 为 `part01.json` ~ `part36.json`（`part36` 补译被漏掉的卡 11 impasto），`batch10` 为 `part01.json` ~ `part26.json`（`part23` 单卡），`batch11` 为 `part01.json` ~ `part37.json`，**待翻译 125 篇**。最新数字以 `status` 输出为准。
- 预览页 `docs/translation-preview/index.html` 已按 `batch11` 的 50 篇重新生成（指纹一致 50 篇，50 卡 / 1456 KB），可直接打开给用户验收。
- 下一批建议沿用同样流程，`--batch` 起新名字（如 `batch12`），不要覆盖 `pilot50` / `batch02` ~ `batch11`。
- 已有通用回填脚本 `backend/logs/readme_translate/patch_part.py`（从 part 所在目录名 `results-<batch>-parts` 自动推导 `tasks-<batch>.json`，可 `--tasks` 覆盖）和打印脚本 `show_units.py <tasks.json> <index...>`，新批次直接复用。
- 接口与前端已接通（见 §5），**不需要**再改接口；剩下的事就是「导出待译 → 助手翻译 → 导入」。

## 1. 最重要的坑：有两套数据库

- 本机开发库：`backend/.env` 里的 `DATABASE_URL`（通常 `127.0.0.1:5432`），**不是**线上用的库。
- 生产容器库：Docker `postgres` 容器，已通过 `docker-compose.yml` 暴露到 `127.0.0.1:55432`。
- **所有翻译 CLI 命令都必须显式带 `DATABASE_URL="$PROD_DB_URL"`**，否则会写进开发库导致线上不生效。

每次开新终端（shell 状态不保留）先取一次：

```bash
cd /c/Users/ZY/Documents/ck1/ilo-agent-demo/backend
export PROD_DB_URL=$(../backend/ilo/Scripts/python.exe -c "
import urllib.parse
pw=[l.split('=',1)[1].strip().strip('\"').strip(chr(39)) for l in open('../.env',encoding='utf-8') if l.startswith('POSTGRES_PASSWORD=')][0]
print('postgresql+psycopg2://ilo:%s@127.0.0.1:55432/ilo_agent' % urllib.parse.quote(pw,safe=''))
")
python_cmd="ilo/Scripts/python.exe"   # 下面统一用 $python_cmd 代指
```

先自检：

```bash
DATABASE_URL="$PROD_DB_URL" $python_cmd translate_readmes.py status
```

## 2. 管线（已实现，直接用）

- 代码：`backend/translate_readmes.py`（CLI）、`backend/src/modules/discovery/readme_translate.py`（切分/占位符/校验/重建）、
  表模型 `backend/src/models/translation.py`（`readme_translations`）。
- 流程：`export` 切块 → 助手翻每个单元 → 写结果 JSON → `import` 校验、重建 Markdown、幂等落库。
- 存放：`readme_translations` 存译文；`collection_records.raw_content` 原文**永不改动**；
  `collection_records.content_digest_zh` 是模型生成的「AI 中文导读」，与逐段译文**完全分开**，不要混用。
- 元信息：`engine="workbuddy-assistant"`、`mode="body_headings"`、`status="done"`，全部由 CLI 自动写入。

### 2.1 导出下一批

```bash
DATABASE_URL="$PROD_DB_URL" $python_cmd translate_readmes.py export \
  --limit 50 --order stars --batch pilot50-next \
  --out logs/readme_translate/tasks-pilot50-next.json
```

- 默认按 stars 降序，**自动跳过中文原文与已翻译卡片**，跳过 `<300` 字符或没有可译单元的卡片。
- 输出会列出每篇的 `item_id / stars / title / units / chars / stop`。`stop=appendix` 表示遇到附录类标题自动停止，
  后续章节（License、Contributing、Citation 等）不翻；`stop=budget` 表示达到 `--budget`（默认 6000 原文可见字符）截断。
- 任务包正文（每张卡的 `units[].src/id/kind/prefix`）都在 `tasks-*.json` 里，**不要整包读进上下文**（很大），按篇切片打印。
- 需要重翻「原文已更新」的卡片时用 `--stale-only`（配合 `import` 的旧译文自动复用）。

### 2.2 逐篇取单元（省上下文）

打印任务包里第 `a`、`b` 两篇（0 起始下标）：

```bash
$python_cmd -c "
import json,sys
sys.stdout.reconfigure(encoding='utf-8')
t=json.load(open('logs/readme_translate/tasks-XXX.json',encoding='utf-8'))
for ci in (a,b):
    c=t['cards'][ci]
    print(f\"=== [{ci}] {c['item_id']} | {c['title']} | units={len(c['units'])} | stop={c['stopped_at']}\")
    for i,u in enumerate(c['units']): print(f'[{i}] {u[\"src\"]}')
"
```

**每批建议 2 篇（合计原文字符 ≤ 约 1.2 万）**，`results-pilot50-parts/partNN.json` 一次写入；
单篇单元多（>100）或长句多时拆成 1 篇一批，避免单次输出被截断。上一个编号顺延，例如 `part05.json`。

### 2.3 结果 JSON 格式

```json
{
  "batch": "pilot50",
  "budget": 6000,
  "results": [
    { "item_id": "gh-xxxx", "units": ["第0个单元的译文", "第1个单元的译文", "...按任务包 units 顺序"] }
  ]
}
```

- `units` 用**数组**最省事：顺序必须与任务包 `plan.units` 一一对应、长度相等（CLI 会校验长度）。
- `source_fingerprint` 可省略再由脚本回填（推荐，避免手抄错）；`import` 时如果指纹不对会报
  `source_fingerprint 不匹配`。回填脚本用通用的 `logs/readme_translate/patch_part.py`：
  ```bash
  "ilo/Scripts/python.exe" logs/readme_translate/patch_part.py logs/readme_translate/results-<batch>-parts/partNN.json
  ```
  它会从 part 所在目录名 `results-<batch>-parts` 自动推导 `tasks-<batch>.json`（也可 `--tasks` 显式指定），
  按 `item_id` 补 `source_fingerprint` 并检查 units 数量/空值。旧的 `patch_pilot50_part.py` 只作历史参考。

### 2.4 导入（校验 + 幂等）

```bash
# 可选：先 --dry-run 看校验结果
DATABASE_URL="$PROD_DB_URL" $python_cmd translate_readmes.py import \
  --file logs/readme_translate/results-pilot50-parts/part05.json

# 正式导入（同一 part 重跑安全：fingerprint 相同且 done 的会 skipped_existing）
DATABASE_URL="$PROD_DB_URL" $python_cmd translate_readmes.py import \
  --file logs/readme_translate/results-pilot50-parts/part05.json
```

输出 JSON 看 `imported / skipped_existing / failed_count / failed / warnings_count`。
- `failed` 里只有失败的卡片会未入库；按 `item_id: uN: 原因` 定位，改完数组对应下标后**重跑同一个 part** 即可（成功过的自动跳过）。
- `warnings`（残留英文词偏多、译文偏短等）不阻塞入库，属正常，不用修。

### 2.5 校验规则与踩坑清单（import 报错时看这里）

1. **占位符必须原样保留**：`⟨0⟩`、`⟨1⟩`… 是代码/链接 URL/图片/HTML 的占位符，编号和集合必须与原文**完全一致**，
   不能翻译、不能增删、不能改编号（可以移动位置）。
2. **必须出现中文**：原文有 ≥3 个英文词而译文不含任何汉字 → 判「未翻译」。
   - 纯型号/产品名（如 `GPT`、`MIT`、单个链接）保持原样没问题（<3 词）；
   - 长模型列表（`Gemini 3.8 Flash、...` 超过 7 词）末尾加「等」即可；
   - 纯型号名过长时加中文注释（如 `GPT（OpenAI 的模型系列）`）。
3. **短命令行例外**：≤7 个英文词且与原文**逐字一致**可放行（如 `sudo xattr ...`），否则得翻成中文。
4. **长度比例**：译文/原文可见长度比需在 `0.12 ~ 2.5` 之间（<0.25 只警告）。不要整段漏译或过度发挥。
5. **一句一单元**：不要合并/拆分单元；标题只要标题文字（`prefix` 由管道自动加回，不要把 `## ` 写进译文）。
6. **保留 Markdown 行内格式**：`**粗体**`、`*斜体*`、`[文字](⟨n⟩)`、反引号代码等照抄骨架，只翻文字部分；
   表格单元（`kind=table_cell`）逐格翻，别补 `|`。
7. **不翻**：代码块、HTML 块、徽章、链接、图片（已被切分器排除在单元外，别手痒补回去）；
   附录/贡献名单/许可证/引用（`export` 的 `stop=appendix` 自动截断，不要再翻后面章节）。
8. **专有名词**：产品/仓库/模型/命令名保留原文；`token/s`、`fps`、`GB` 等保留；技术术语用通行中文译法
   （上下文、显存、量化、回测、占位符等），必要时「中文（English）」并列。
9. **一致性**：同一篇内同一术语译法保持一致；「Dive in」这类界面按钮保留英文并加中文括注。
10. **不要动** `raw_content`、`content_digest_zh`、`engine/mode/status`；写库只走 `translate_readmes.py import`。
11. **占位符多写/漏写**（pilot50 实际踩坑最多）：原文常被切成相邻单元（如 `... release, install` | `this source with ⟨0⟩ or use the`），
    原文里属于哪个单元的占位符就留在那个单元，不要为了「顺」把 `⟨0⟩` 挪到隔壁；写完后落笔前逐单元数一下 `⟨n⟩` 的个数与编号。
12. **表格里的品牌名/键名单元**（如 `DataForSEO + GSC`、`GSC + GA4`、`Debian, Ubuntu, Mint, Pop!_OS: ⟨0⟩`）本身 ≥3 个英文词且无汉字，
    会被判「未翻译」：给它加中文限定即可，例如「适用于 Debian、Ubuntu、Mint、Pop!_OS：⟨0⟩」「DataForSEO + GSC（数据源）」；
    单一型号（`macOS`、`GSC`、`Windows`）保持原样可通过（<3 词）。
13. **作者名单单元**（一长串 `Name⟨0⟩1,2⟨1⟩…`）必须带至少一个汉字（前面加「作者：」即可），否则整单元被判未翻译。
14. **单单元译文过短会直接失败**（`batch03` 踩到）：长度比 `<0.12` 不是警告而是**失败**（报
    `u5: 译文过短: 3/31 字符（0.10）`）。常见于相邻单元本是一句话、拆开后中间链接单元只承接了「接口。」这类两三个字。
    对策：让该短单元承接更多文字（如「相应接口。」→「主仓库中的相应接口。」），或调整前后单元的切分位置，别让某个单元只剩标点级内容。
15. **纯英文的公司名/品牌名括注不算中文**（`batch03` 踩到）：`**[Claude Code](⟨0⟩)**（Anthropic）`、`hopper（Qwen3.5-4B + LoRA）`
    仍判「未翻译」——括号里必须有汉字，写成「（Anthropic 公司）」「hopper 方案（Qwen3.5-4B + LoRA）」「Homebrew Cask 安装」。
16. **表格里的纯英文行/列**（`x86_64-linux-gnu, GCC 14.2.0`、`Ornith-1.5-35B-A3B, EXL3 4 bpw, SGLang XPU + MTP`、
    `ChatGPT, Perplexity, Claude`）加中文引导词即可：`平台：x86_64-linux-gnu、GCC 14.2.0`、（模型/量化/引擎）等。
17. **繁简与错别字**：模型偶尔产出繁体或音译误写（如「要為演示」「超前一顿」），导入前通读一遍，批量替换成简体/正确词再导。
18. **校验失败的修复方式**：改 partNN.json 对应 `units[i]` 后**不要重新 `patch_part.py`**（指纹没变，重 patch 也可但非必要），
    直接 `import` 同一个 part 文件即可——已成功的篇会自动 `skipped_existing`，只导失败的那篇。
19. **代码块/命令单元也会被校验**（`batch04` 踩到）：`npm install …`、`docker pull …`、`sh -eu -c '…'`、Python/TS 片段
    若 ≥3 个英文词且无汉字同样判「未翻译」。对策：在行尾加中文注释（`# 安装依赖` / `// 导入核心 API`），
    或把英文注释改写成中文；一次 import 只报第一篇的第一个/全部失败单元，修完再导即可（同 part 的 `import` 是幂等的）。
20. **`show_units.py` 不做占位符检查**：长表格/徽章行里的 `⟨n⟩` 必须逐个对齐；批量生成 part 建议用 `mk_partNN.py`
    脚本写数组（纯 ASCII 引号 + `ensure_ascii=False`），比手写 JSON 不易漏占位符。注意 shell heredoc 里出现
    `PowerShell` 字样可能被安全策略拦截，把脚本写成文件再执行最稳。
21. **`export` 必须带 `DATABASE_URL="$PROD_DB_URL"`**（`batch04` 踩到）：漏带会连到开发库，跳过统计与生产不符，
    导出的 50 篇会混入已翻译/非待译卡片；核对跳过统计与 `status` 一致再开译。
22. **数值/单位不可改写**：原文「0.13 to 0.38 s」不能写成「0.13 至 38 毫秒」（`batch02` 踩过）；时间、毫秒、百分比照抄数字。
23. **写 part 前先本地自检**（`batch05` 经验，强烈建议固定成脚本）：对每个单元核对 ① `⟨n⟩` 占位符集合与原文完全一致；
    ② 原文 ≥3 个英文词且译文无汉字 → 判未翻译；③ `len(译)/len(原)` 不小于 0.12。三关都过再写 JSON，能避免反复
    `import` 试错。`batch05` 靠这一步一次性通过 24 个 part 中的绝大多数。
24. **纯英文标题/品牌/版本单元要加中文限定**（`batch05` 高频）：`CSS vs SCSS vs LollipopCSS`、`Awesome Jev / TypeSafe`、
    `iOS 27.2 beta 1 – beta 2`、`DINOv3 ViT-S/16 模型`、`Poly Haven、Sketchfab、Poly Pizza 三家素材库`、
    `Cloudflare Workers AI 平台` 等，字面照抄会被判「未翻译」。短表头（如 `RL`、`IH`）保持原文即可（≤7 词例外）。
25. **译文单元数量必须与原文一一对应**：写数组时最容易漏一整行（如把原文两行合成一行），后续所有占位符都会错位。
    自检里加 `len(src)==len(out)` 断言，`batch05` 的 `part05`/`part15` 就靠这条抓出了漏行。
26. **完全相同的仓库可复用译文**（`batch04`/`batch05` 均有）：`Gemini-Config-Checker` 系列仓库的英文单元逐字相同，
    可比对 `src` 列表后直接复用已入库译文；`batch05` 前 9 篇复用 `batch04` 的 part24 译文，一次导入成功。
27. **占位符必须按序列比对，不能只比集合**（`batch06` 高频）：`⟨0⟩/⟨1⟩` 互换、重复次数不符都会让表格/徽章行语义错位。
    自检写 `re.findall(r'⟨\d+⟩', src) != re.findall(r'⟨\d+⟩', out)`，比 `set(...)` 严格；`part23` 的 `laya` u8 就卡在这里。
28. **纯数字/速率表头也要含汉字**（`batch06`）：`3153 tok/s`、`1.52M tokens`、`vLLM 0.32 MTP3` 会被判「未翻译」；
    改成「每秒 3,153 token」「152 万 token（词元）」「vLLM 0.32 MTP3（旧版）」再导。
29. **数值与单位照抄**（`batch06`）：`0.12 to 0.31 s` 写成「0.12 至 0.31 秒」可以，但别改成「0.12 至 31 毫秒」；
    token/s、GiB、上下文长度（263k / 499k / 990k）都不要自作换算。
30. **长篇表格优先拆单篇 part**（`batch06` 经验）：95 单元以上的长 README 单独建 `partNN.json`，
    表格行逐行对齐；`import` 报「译文偏短」多为表头/短标签，属 warning，不阻塞入库。
31. **批次完整性收尾**（`batch06` 新增）：导入完用脚本比对 `tasks-<batch>.json` 与所有 `results-<batch>-parts/part*.json`
    的 `item_id`，确认 `missing/extra/dup` 都是空，再 `status`、重建预览页，最后更新 §0 交接状态。
32. **别信「下一篇是下一号」的直觉，逐 part 记录卡片号**（`batch07` 踩到）：`part19` 是卡 30、`part20` 是卡 31，
    接着直接从卡 33 开了 `part21`，卡 32（`gh-1354991682`）被整篇漏掉；直到 49 篇全导完做覆盖校验才发现。
    对策：每写完一个 `mk_part` 就把 `(part号 → 卡片下标)` 记在草稿里，收尾用覆盖脚本对 `tasks-*.json` 全量比对。
33. **占位符顺序在短句里最容易翻车**（`batch07` 高频）：中文习惯把「[链接](⟨n⟩) 中的 ⟨m⟩」写成「⟨m⟩ 在链接里」，
    但原文序列是 `⟨n⟩` 在前。`check_write` 的序列比对会直接抓出来，改写成「⟨n⟩（位于 ⟨m⟩ 中）」这类顺序一致的句式即可。
34. **表格/清单型长文一次一篇**（`batch07` 经验）：`frontier-harness-eval/eval`（87 单元，大量纯表头/耗时单元格）、
    `openJev-verdict-2.0`（88 单元）单独建 part；`Oh My Pi`、`mini-SWE-agent`、`GitHub Copilot CLI` 这类 3 词以上的
    工具名按 rule 2 加中文限定（如「Oh My Pi（框架）」），纯耗时 `43m 48s` 译成「43 分 48 秒」更自然，比例也安全。
35. **`batch08` 新增自检工具 `b08_util.py`**：`check_write([(idx, item_id, units), ...], outfile)` 一次完成占位符序列比对 +
    中文存在性 + 长度比检查，全过才写 `results-batch08-parts/partNN.json`；`mk_part_b08_NN.py` 顶部 `sys.path.insert(0, 'logs/readme_translate')`
    后导入即可，后续批次可复制改名（如 `b09_util.py`）。
36. **占位符顺序仍是最高频错误（`batch08` 及之前，旧自检时代的 26 处）**：`batch09` 起已改用后端同源自检（见第 38 条），**顺序无关**，不要为迁就顺序硬改中文语序；`mk_part` 跑完仍必看 `issues` 列表再 patch/import；
    `import` 阶段只报「译文不含中文（疑似未翻译）」的单元（如 `MP4、MOV、M4V`、`PNG、JPEG、HEIC、TIFF` 这类纯格式枚举），
    加中文前缀（「视频格式：」「图片格式：」）重写该 part 重导即可，已导入的其余卡片会走 `skipped_existing`。
37. **同一批里单篇单元数差异大**：`batch08` 既有 10 单元的小文，也有 88 单元的 `ComfyUI-VOSR2`、69 单元的 `iOS-GPS-Spoofer`，
    仍按「2 篇/part，长文单独 1 篇/part」推进，`part01`~`part31` 覆盖卡 0~49 全部 50 篇；收尾用覆盖脚本核对
    `missing/extra/dup` 为空、`bad_len` 为空再重建预览页。
38. **自检改用与后端同源的 `trl_check.py`（`batch09` 起）**：旧的 `b08_util.py` 自行实现规则，比后端更严——
    它按**顺序**比对占位符，但后端 `validate_unit` 是 `sorted()` 比对、`restore_text` 按编号还原，**顺序无关**；
    `batch08` 为此白改了 26 处。现在 `trl_check.build_checker('<batch>')` 直接调用后端 `validate_unit`，
    并保留「短命令原样保留」例外、>2.5 倍过长、残留英文 warning 等规则，`import` 不再有意外报错。
    整批离线预检：`python logs/readme_translate/trl_check.py <batch>`（不连库）。
    新批次只需 `bXX_util.py` 一行 `check_write = build_checker('batchXX')`。
39. **别跳号分 part（`batch09` 教训）**：`part06` 导了卡 9、10，`part07` 从卡 12 开始，卡 11（`impasto`，93 单元）整篇被漏；直到 50 篇全导完覆盖校验才抓出，补成 `part36.json`。每次写 `mk_part` 后记录「part → 卡片下标」，收尾必须跑覆盖校验（50/50、missing/extra/dup/bad_len 全空），不要只看总数。

## 3. 每批完成后核对

```bash
DATABASE_URL="$PROD_DB_URL" $python_cmd translate_readmes.py status
```

- `已翻译（当前版本）` 增加的数量 = 本批成功导入的篇数。
- 抽查接口（服务在 `127.0.0.1:8000`，走 prod 库）：

```bash
curl -s --noproxy '*' http://127.0.0.1:8000/api/v1/discover/cards/<item_id>/content \
  | $python_cmd -c "import json,sys;d=json.load(sys.stdin);t=d.get('translation') or {};print(d.get('origin'),len(d.get('content_zh') or ''),t.get('is_fresh'),t.get('stopped_at'))"
```

- 回归测试（改了管线代码才需要）：`$python_cmd -m pytest tests/test_api_contract.py tests/test_readme_translate_reuse.py -q`

## 4. 预览页（用户不进网站也能看）

```bash
# 1) 导出某批已入库译文的预览数据（默认写到 docs/translation-preview/preview-data.json，可用 --out 覆盖）
DATABASE_URL="$PROD_DB_URL" $python_cmd translate_readmes.py preview --batch pilot50 \
  --out ../docs/translation-preview/preview-data.json
# 2) 生成自包含静态页 docs/translation-preview/index.html（默认中文、逐篇可切英文原文；去掉远程图片）
cd ../frontend && node scripts/build-translation-preview.mjs
```

- 预览页把「中文译文 · 逐段翻译」与「AI 中文导读」分开标识，避免混淆。
- 若只想预览本批已完成的卡片，直接生成即可（`preview` 会跳过尚未入库的卡片）。

## 5. 接口与前端（已完成，勿重做）

- 后端：`GET /api/v1/discover/cards/{card_id}/content` 返回 `content`（英文原文快照）、`content_zh`（逐段译文，
  仅当译文指纹与当前原文一致才返回值，否则为 `null`）、`translation`（engine/mode/status/translated_at/
  source_fingerprint/stopped_at/appendix_skipped/is_fresh 等）。
- 前端：`frontend/src/features/learning/` 中 `store.ts` 的 `contentLang`（默认 `zh`，无译文自动退回 `en`）、
  `LearningDrawer.tsx` 的 中文/English 切换、译文标记与覆盖范围说明；样式在 `LearningDrawer.module.css`。
- 构建：改前端后 `cd frontend && npm run build`（后端同源托管 `frontend/dist`）。
- 新增翻译后**不需要**重启后端；接口实时查 `readme_translations`。

## 6. 剩余批次的节奏建议

1. 每次开工先 `status` 看剩余待译数。
2. `export --limit 50 --batch pilotXX-next`（按 stars 顺序）。
3. 每 2 篇一个 `partNN.json`，写 `results-<batch>-parts/` 下；用通用脚本 `patch_part.py` 补指纹后 `import`。
4. 一个 part 导完顺手 `status`；每完成 50 篇左右更新一次预览页给用户看。
5. `backend/logs/` 被 `.gitignore` 忽略，任务包/结果/脚本只在本机；若换机器或清理了 logs，
   重新 `export` 即可（待译集合已落库，导出会自动跳过已翻译的卡片）。
6. 全部翻完后：`status` 确认 `待翻译: 0`；再 `preview` + 重建预览页；如需提交，把 `backend/translate_readmes.py`、
   `backend/src/models/translation.py`、`alembic` 迁移、`backend/src/modules/discovery/readme_translate.py`、
   接口/前端改动、预览构建脚本一起 commit（logs 与 .env 不入库）。
