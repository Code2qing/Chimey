# MemoFlow Vega Sidecar (`sidecars/vega`)

基于原生 [`vegaml`](https://github.com/NandhaKishorM/vegaml)（`>=0.16.5`）独立部署的 System-One Sidecar 服务，直接利用 Vega-U（冻结 LLM 读取器 + 14.3M 物理决策引擎 + TTT 线性头 + 校准/Review Band + `outbound` OOD 分布外拒识），并对外暴露兼容 TypeSafe Jev 标准的 `POST /v1/systemone` HTTP 接口，供 MemoFlow Stage 1 作为可选语义兜底节点调用。

与 MemoFlow 主容器完全解耦，不向主项目 `pyproject.toml` 引入 `torch` / `transformers` / `vegaml` 等重型依赖。

---

## 1. 在支持平台上运行（Linux / Apple Silicon，使用 `uv`）

> **运行环境要求**：本目录已通过 [`.python-version`](.python-version) 与 [`pyproject.toml`](pyproject.toml) 将 Python 锁定为 **3.12**（`>=3.12,<3.13`）。由于 `vegaml` 依赖 `torch>=2.4` 而 PyTorch 已停止发布 Intel macOS（`macosx_x86_64`）预编译包，**不支持原生 Intel Mac**；请在 **Linux 服务器（CPU / CUDA）**、**Apple Silicon Mac** 上直接运行，或使用第 4 节的 **Docker 容器**。

```bash
cd sidecars/vega

# 若之前建过错误版本的空 .venv，可先清理再重建（.python-version 会自动锁定 3.12）
# rm -rf .venv
uv venv
uv pip install --torch-backend=cpu -e .

# 若服务器配备 NVIDIA GPU，将安装命令替换为（按服务器 CUDA 版本选用 auto 或 cu124）：
# uv pip install --torch-backend=auto -e .
```

### 拟合与校准（生成 `Policy` 策略目录）

如果你已在 MemoFlow 主库中积累了大量历史群聊消息，可直接运行主项目提供的离线抽样打标脚本（自动对齐 Stage 1 过滤规则、4 条上文窗口和 4 桶边界抽样，并附带后文反应供强 LLM 辅助打标）：

```bash
# 在 MemoFlow 项目根目录执行（第 1 步抽样 + 第 2 步利用已配置 LLM 自动打标并按时间切分）
uv run python scripts/build_vega_stage1_dataset.py --mode all --target-total 2400

# 完成后将生成 data/vega_stage1/{train,cal,eval}.jsonl 与 low_confidence_review.jsonl
# 若手工抽检修正过 labeled_audit.jsonl，可快速重切分：
uv run python scripts/build_vega_stage1_dataset.py --mode split
```

也可以手动准备标注样本（支持 `.jsonl` 或 `.csv`，建议 200~500+ 条群聊历史样本，`chat` 与 `utility` 覆盖常见边界）：

- `.jsonl` 示例（支持 `expected` 或 `gold` 键）：

```json
{"state": "[最近上文]\n张三: 刚升级了 pg16\n[待判断消息]\n李四: 我这边一直报 permission denied 怎么解", "expected": {"intent": "utility"}}
{"state": "[待判断消息]\n王五: 哈哈哈哈绝了今天真离谱", "expected": {"intent": "chat"}}
```

- `.csv` 示例：

```csv
state,intent
"[待判断消息]\n李四: 我这边一直报 permission denied 怎么解",utility
"[待判断消息]\n王五: 哈哈哈哈绝了今天真离谱",chat
```

执行拟合与校准（调用 `vegaml.fit_policy`，一次产出 TTT 线性头、温度/保形校准、Review Band 以及 `outbound` OOD 残差上限，写入 `./policy`）：

```bash
.venv/bin/python fit.py \
  --train ../../data/vega_stage1/train.jsonl \
  --calibration-rows ../../data/vega_stage1/cal.jsonl \
  --eval ../../data/vega_stage1/eval.jsonl \
  --out ./policy \
  --threads 1 \
  --target-precision 0.90 \
  --threshold 0.60
```

> - 留空 `--model` 与 `--backbone` 时，默认加载 **`nandakishorm/vega-U` 决策引擎（根目录端口）** + **`Qwen/Qwen3.5-0.8B` 冻结 LLM 底座**。
> - 如需切换其他内置组合，可传 `--model 4b`（对应 `Qwen/Qwen3.5-4B`）或 `--model gemma-1b`（对应 `google/gemma-3-1b-it`，需配置 `HF_TOKEN`）；若底座已下载至本地镜像目录，通过 `--backbone /path/to/Qwen3.5-0.8B` 指定（目录最后一段名须与端口名一致）。
> - 默认自动按 25% 分层留出校准集；也可通过 `--calibration-rows cal.jsonl` 显式指定。
> - 确认输出 `Served heads` 中包含 `['intent']`，且 `Outbound guard` 已输出残差阈值。

#### `fit.py` 参数完整说明

| 参数 | 必填/默认值 | 作用与影响范围 |
| --- | --- | --- |
| `--train` | **必填** | 训练集文件路径（支持 `.jsonl` 或 `.csv`）。未传 `--calibration-rows` 时，内部自动按 25% 分层切出校准集，其余 75% 用于拟合 TTT 线性头。 |
| `--out` | **必填** | 策略导出目录（如 `./policy`），会写入 `heads.npz`、`calibration.json`、`questions.json` 与 `manifest.json`，供 `server.py` 的 `VEGA_POLICY_DIR` 加载。 |
| `--eval` | 可选（`None`） | 独立留出验证集（`.jsonl` 或 `.csv`）。仅用于在导出前按与 MemoFlow 一致的判定口径打印离线 `acc` / `precision` / `recall` / `abstain` / `outbound` 统计，**不参与**拟合或校准。 |
| `--calibration-rows` | 可选（`None`） | 独立的校准集文件（`.jsonl` 或 `.csv`，至少 10 条）。传入后，`--train` 会 100% 用于拟合 TTT 线性头，校准（温度、保形阈值、Review Band、OOD 残差上限）专门在这份数据上计算。 |
| `--model` | 可选（留空=`0.8b`） | 指定 Vega 决策引擎 Checkpoint / 内置端口变体：`0.8b`（默认，配 `Qwen/Qwen3.5-0.8B`）、`4b`（配 `Qwen/Qwen3.5-4B`）、`gemma-1b`（配 `google/gemma-3-1b-it`）、其他 Vega Hub 仓库或 `vegaml.attach` 本地目录。**不能填纯 LLM 仓库**。 |
| `--backbone` | 可选（`None`） | 显式覆盖冻结 LLM 底座路径或 Hub ID（交给 `AutoModelForCausalLM` 加载）。主要用于指定**本地已下载权重目录**或**镜像仓库**；若与内置 `--model` 同时传入，目录/仓库最后一段名必须与对应端口一致（见下方规则）。 |
| `--device` | 可选（自动） | 运行设备：`cpu` / `cuda` / `mps`。留空由 PyTorch 自动选择。 |
| `--threads` | 可选（未设） | CPU 线程数（仅 `cpu` 设备生效）。默认 `Qwen3.5-0.8B` 在 CPU 上强烈推荐 `--threads 1`；`gemma-1b` 推荐 `--threads 4`。 |
| `--quantize` | 可选（不量化） | 仅支持 `int8`，对 CPU 上的底座模型线性层做动态 int8 量化（降低内存占用，拟合与线上推理建议保持一致）。 |
| `--target-precision` | 默认 `0.90` | **写入策略**：拟合 Review Band 自动放行线时要求达到的目标精确率（按单侧 95% Wilson 置信下界计算）。值越高越保守（误触发更少，更多边界样本进入 `route="review"`）。 |
| `--alpha` | 默认 `0.10` | **写入策略**：Split-Conformal 保形预测允许的最大误覆盖率（即保形预测集目标覆盖率为 `1 - alpha = 90%`），影响 `prediction_set` 宽度与 `abstain` 拒答敏感度。 |
| `--folds` | 默认 `5` | 拟合 TTT 线性头时的分层交叉验证折数。仅当交叉验证准确率同时击败随机基线和原生零样本引擎时，该头才会被启用；同时决定最低样本数（二分类至少需 `2 * folds` 条训练 + 10 条校准）。 |
| `--threshold` | 默认 `0.60` | **仅用于 `--eval` 离线预览**：当某条样本未进入 `route="auto"` 时的概率兜底阈值（对应 MemoFlow `.env` 的 `PROACTIVE_STAGE1_SYSTEMONE_THRESHOLD`），**不会写入**导出的 `./policy` 文件。 |

#### `--model` 与 `--backbone` 配合与冲突规则

- **只传 `--model`（推荐日常用法）**：例如 `--model 4b` 或 `--model gemma-1b`，自动拉取对应的 `vega-U` 端口与官方 HuggingFace 底座。
- **两者同时传（用于离线目录 / 私有镜像）**：例如 `--model 4b --backbone /data/models/Qwen3.5-4B`——**不冲突**，表示使用 `4b` 端口并从本地目录加载 4B 底座（注意目录名必须叫 `Qwen3.5-4B`）。
- **两者指向不同底座（会冲突）**：例如 `--model 4b --backbone google/gemma-3-1b-it` 或 `--model 0.8b --backbone /data/my-qwen`，`fit.py` / `server.py` 会在启动前直接拦截报错，避免浪费时间拉取权重后再失败。
- **使用未内置端口的第三方 LLM**：不能直接填 `--backbone`，需先运行 `vegaml.attach(...)` 生成自带 `port.safetensors` 的本地目录，再将该目录传给 `--model`。

### 启动 HTTP 服务

```bash
# 加载拟合好的策略目录（推荐）
VEGA_POLICY_DIR=./policy \
VEGA_THREADS=1 \
VEGA_API_KEY=your-optional-token \
.venv/bin/uvicorn server:app --host 0.0.0.0 --port 8001

# 或不挂载策略目录，直接以零样本模式启动
VEGA_THREADS=1 \
.venv/bin/uvicorn server:app --host 0.0.0.0 --port 8001
```

健康检查与模型信息：

- `GET /health`：返回运行状态与模式（`policy` / `zero-shot`）
- `GET /v1/model`：返回当前加载的 `backbone`、最大长度、线程数、量化状态、已拟合头与 `outbound` 上限
- `POST /v1/systemone`：兼容 TypeSafe Jev 协议的评估入口

> 依赖解析说明：为同时支持按 `TORCH_BACKEND` 动态选择 `cpu` / `cuda` 后端，本目录不锁定单一 `uv.lock`，构建与安装时按环境解析兼容的 `vegaml` / `torch` 版本。

---

## 2. CPU 部署调优建议

根据 `vegaml` 官方 CPU 实测（`docs/cpu.md`）：

- **默认 `Qwen3.5-0.8B` 在无 GPU 的 CPU 环境下强烈建议设置 `VEGA_THREADS=1`**（默认已在 `Dockerfile` 中预设）。由于 Qwen3.5 的 linear-attention 在 CPU 回退实现不适合多线程，PyTorch 默认 4 线程反而会明显变慢；设为 `1` 可显著提速且结果逐比特一致。
- **追求更低 CPU 延迟**可切换纯 Transformer 底座 `google/gemma-3-1b-it`（需在 HuggingFace 同意协议并注入 `HF_TOKEN`），配合 `VEGA_THREADS=4`（拟合与推理需使用同一底座）。
- **低内存主机**（无法容纳约 3.75 GB float32 权重）可开启 `VEGA_QUANTIZE=int8`（权重降至约 0.95 GB，建议在留出集上实测延迟与精度权衡后再上线）。

---

## 3. 无标注线上漂移检测（可选）

`vegaml` 自带 `vegaml-calibrate check`，无需人工重标即可检测线上群聊分布是否相对 `policy/calibration.json` 发生漂移（基于 PSI、平均置信度与 Review 率）：

```bash
.venv/bin/vegaml-calibrate check \
  --answers recent_answers.jsonl \
  --calibration ./policy/calibration.json
```

当输出状态为 `watch` 或 `recalibrate` 时，重新抽样标注近期群聊消息并运行 `fit.py` 更新 `./policy` 即可。

---

## 4. Docker 构建与运行

```bash
cd sidecars/vega

# CPU 镜像（默认）
docker build -t memoflow-vega:latest .

# GPU CUDA 镜像（示例：--build-arg TORCH_BACKEND=cu124 或 auto）
docker build --build-arg TORCH_BACKEND=auto -t memoflow-vega:cuda .
```

启动容器（挂载拟合好的 `./policy` 目录及 HuggingFace 缓存卷避免每次重启重复拉权重）：

```bash
docker run -d \
  --name memoflow-vega \
  -p 8001:8001 \
  -e VEGA_POLICY_DIR=/app/policy \
  -e VEGA_THREADS=1 \
  -e VEGA_API_KEY=your-optional-token \
  -v "$(pwd)/policy:/app/policy:ro" \
  -v memoflow_vega_hf_cache:/app/.cache/huggingface \
  memoflow-vega:latest
```

---

## 5. 架构分层与环境变量参考

`vegaml` 运行时分为四层，各参数归属不同层次，请勿混填：

| 层次 | 对应参数 | 作用对象与注意点 |
| --- | --- | --- |
| **① 决策引擎 + 端口**（14.3M `engine.safetensors` + `port.safetensors`） | `VEGA_MODEL` / `fit.py --model`（对应 `vegaml.load(repo_or_path)`） | 指定 Vega 引擎 Checkpoint：**留空/`0.8b`**（`nandakishorm/vega-U` 根目录）、**`4b`**（`Qwen3.5-4B/`）、**`gemma-1b`**（`gemma-3-1b-it/`）、其他 Vega Hub 仓库或 `vegaml.attach` 产物目录。**不可直接填纯 LLM 仓库（如 `Qwen/Qwen3.5-0.8B`）**。 |
| **② 冻结 LLM 底座**（`AutoModelForCausalLM`） | `VEGA_BACKBONE` / `fit.py --backbone`（对应 `vegaml.load(..., backbone=...)`） | 指定实际读取文本的冻结语言模型（默认由引擎 `vega_config.json` 决定，即 `Qwen/Qwen3.5-0.8B`）。在 `vega-U` 通用引擎下，会同时用路径最后一段名（basename）去匹配 `port.safetensors` 子目录，因此本地镜像目录名须与端口名一致（如 `/data/Qwen3.5-0.8B`）；未内置端口的第三方 LLM 须先 `vegaml.attach` 生成引擎目录后再通过 `VEGA_MODEL` 加载。 |
| **③ 业务策略层**（TTT 线性头 + 校准 + OOD 残差限制） | `VEGA_POLICY_DIR`、`VEGA_POLICY_VERIFY` | 指向 `fit.py` 导出的策略目录或 Studio `.zip`。**注意**：若策略基于 `gemma-1b` 等非 0.8B/4B 底座训练，启动服务时须同时显式指定 `VEGA_MODEL=gemma-1b`（或对应 `VEGA_BACKBONE`），否则 `server.py` 启动校验会直接报错拦截。 |
| **④ HTTP 协议逻辑名** | MemoFlow `.env` 的 `PROACTIVE_STAGE1_SYSTEMONE_MODEL` | 仅用于 `/v1/systemone` 请求体与响应体中的 `"model"` 标识字段（对接 TypeSafe Jev 云端时选模型用），发给本 Sidecar 时**不会**切换引擎或底座。 |

完整环境变量列表：

| 变量 | 默认值 | 作用层次 | 说明 |
| --- | --- | --- | --- |
| `VEGA_MODEL` | `""` | 决策引擎 Checkpoint | 留空/`0.8b` 默认 `nandakishorm/vega-U` 根目录（自动配 `Qwen/Qwen3.5-0.8B`），支持 `4b`、`gemma-1b`、Vega Hub repo 或 `vegaml.attach` 本地目录 |
| `VEGA_BACKBONE` | `""` | 冻结 LLM 底座 | 覆盖底座模型（Hub ID 或本地权重目录，目录 basename 须与引擎端口名一致） |
| `VEGA_DEVICE` | `""` | 引擎 + 底座 | 推理设备：`cpu` / `cuda` / `mps`，留空自动检测 |
| `VEGA_THREADS` | `1`（Docker） | 底座（CPU） | 仅在 CPU 模式生效的 PyTorch 线程数（缓解 Qwen3.5 linear-attention CPU 回退，GPU/MPS 自动忽略） |
| `VEGA_QUANTIZE` | `""` | 底座（CPU） | 填 `int8` 仅对底座模型线性层开启 CPU 动态 int8 量化（决策引擎本身不量化） |
| `VEGA_MAX_LEN` | `""` | 底座输入上限 | 可选覆盖 `vega_config.json` 中的 prompt 最大 token 上限 |
| `VEGA_POLICY_DIR` | `""` | 业务策略层 | `fit.py` 导出的策略目录或 Studio `.zip` 路径；留空则以零样本引擎模式运行 |
| `VEGA_POLICY_VERIFY` | `true` | 业务策略层 | 策略校验级别：`true`（校验哈希、引擎与底座一致）、`signed`（强制验证签名）、`false`（跳过） |
| `VEGA_API_KEY` | `""` | HTTP 鉴权 | 可选 Bearer Token 鉴权密钥，留空不鉴权 |
| `VEGA_JEV_STRICT` | `0` | HTTP 协议 | 设为 `1` 时剥离 `x_vega_*` 扩展字段，严格匹配 TypeSafe Jev 响应字段 |
| `VEGA_WARMUP` | `1` | 服务启动 | 设为 `0` 可跳过启动期预热推理 |
| `VEGA_INFER_TIMEOUT` | `30.0` | HTTP 保护 | 单次推理超时秒数（超时返回 504；设为空或 `<=0` 不限） |
| `VEGA_LOG_LEVEL` | `INFO` | 观测日志 | Sidecar 推理日志级别（`DEBUG` / `INFO` / `WARNING`） |
| `VEGA_ANSWER_LOG_PATH` | `""` | 审计与漂移监控 | 可选 JSONL 审计日志输出路径（留空不落盘，可用于后续漂移检查与灰区抽检） |

---

## 6. 在 MemoFlow `.env` 中接入

```dotenv
PROACTIVE_STAGE1_SYSTEMONE_ENABLED=true
PROACTIVE_STAGE1_SYSTEMONE_URL=http://127.0.0.1:8001/v1/systemone
PROACTIVE_STAGE1_SYSTEMONE_API_KEY=your-optional-token
PROACTIVE_STAGE1_SYSTEMONE_MODEL=vega-stage1
PROACTIVE_STAGE1_SYSTEMONE_TIMEOUT=5.0
PROACTIVE_STAGE1_SYSTEMONE_THRESHOLD=0.60
```

> 若未来切换为 TypeSafe 官方 Jev 或其他兼容 `/v1/systemone` 的服务，仅需修改上述 `.env` 中的 URL、Key 与模型名即可，MemoFlow 主体代码无需改动。

---

## 7. `POST /v1/systemone` 响应字段与判定口径

响应由 [`protocol.py`](protocol.py) 按 TypeSafe Jev 协议格式化；默认开启非严格模式，当 `vegaml` 返回非空扩展字段时会一并透传（设置 `VEGA_JEV_STRICT=1` 则剥离所有 `x_*` 字段）。

### 顶层字段

- `model`：逻辑模型名，原样回显请求体的 `model`（默认 `"vega-stage1"`），仅用于协议标识。
- `answers`：按问题 ID 索引的答案字典（MemoFlow Stage 1 固定为 `answers.intent`）。
- `usage`：`input_tokens` 透传 `vegaml` 返回的 `n_tokens`（输入上下文与题目总 token 数）；非自回归直出决策不生成文本，`output_tokens` 固定为 `0`。

### `answers.intent` 字段说明

| 字段 | 类型/归属 | 含义与 MemoFlow 消费方式 |
| --- | --- | --- |
| `type` | 标准 Jev | 题型，固定为 `"choice"`。 |
| `choice` | 标准 Jev | 最高概率对应的类别标签：`"utility"` 或 `"chat"`。 |
| `probabilities` | 标准 Jev | 各类别概率分布（保留 6 位小数），如 `{"chat": 0.15, "utility": 0.85}`。 |
| `confidence` | 标准 Jev | 由 `probabilities` 按 `(n * p_max - 1) / (n - 1)` 计算的概率优势度；二分类（`n=2`）下等价于 `2 * p_max - 1`（即两类概率差，范围 `0 ~ 1`）。 |
| `x_answer_confidence` | Vega 透传 | `vegaml` 原生输出的原始 `confidence`；与 Jev `confidence` 计算口径不同，**MemoFlow 线上判定不依赖这两个字段**。 |
| `x_vega_readout` | Vega 透传 | 实际使用的读出路径（如 `"engine"` 表示零样本/物理引擎路径，`"ttt"` 表示拟合后的 TTT 线性头）。 |
| `x_vega_prediction_set` | Vega 透传 | Split-Conformal 保形预测集（如 `["utility"]` 或 `["chat", "utility"]`），体现风险水平 `alpha` 下的合理候选集合宽度。 |
| `x_vega_route` | Policy 模式 | Review Band 路由结论（`"auto"` / `"review"`）；命中 `"auto"` 且 `choice == "utility"` 时，MemoFlow 会直接触发，不再额外卡概率阈值；为 `"review"` 时回退走 `probabilities.utility >= 0.60` 阈值并交由 Stage 3 强模型把关。 |
| `x_vega_abstain` | Policy 模式 | 置信度低于拟合校准下限时的弃权标记；为 `true` 时 MemoFlow 强制否决触发。 |
| `x_vega_outbound` | Policy 模式 | 输入相对校准集属于分布外（OOD）未知样本的拒识标记；为 `true` 时 MemoFlow 强制否决触发。 |

### 零样本调试关注点

- 未挂载 `VEGA_POLICY_DIR`（零样本模式）时，MemoFlow `parse_system_one_response` 实际触发条件为：`choice == "utility"` 且 `probabilities.utility >= PROACTIVE_STAGE1_SYSTEMONE_THRESHOLD`（默认 `0.60`）。
- 调试零样本时主要观察正样本与“带问号闲聊”边界样本在 `probabilities.utility` 上的区分度；边界粘连或概率偏低/偏高问题可在积累历史样本后通过 `fit.py` 拟合 `./policy` 校准解决。
