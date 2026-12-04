---
guide_template:
  roles: [designer]
  modes: [two_phase]
  order: 1
---
# 设计文档模板（design/<design_id>.md）

> 用法：`design init --task task-<design_id>` 生成的骨架即本模板；正文由作者补全，
> meta 块由引擎维护（`design sync` / `design revise` 写入），不要手改 meta JSON。

## 1. 必填结构

```markdown
# <标题>

<!-- design:section id="1" -->
## 1. 问题
（现象、缺口、后果；可引用现场证据）

<!-- design:section id="2" -->
## 2. 目标与非目标

<!-- design:section id="alternatives" -->
## 3. 备选方案与取舍
（每个被否方案写清**为什么被否**；只写采纳方案的好处不算数。没有备选就写「无备选，因为只有一条可行路径」并给出理由）

<!-- design:section id="rollback" -->
## 4. 回退方案
（回退要能执行：指名文件 / 命令 / 数据迁移方向。「视情况回退」不算可执行）

<!-- design:decision id="D1" status="accepted" -->
### D1 <决策标题>
（决策 + 理由 + 后果；reviewer 按 decision id 逐条核验）

<!-- BEGIN CARD MAP -->
```json
{"schema": "orchd.design-card-map/1", "cards": []}
```
<!-- END CARD MAP -->
```

## 2. 写作纪律

1. **section / decision id 稳定**：标题可改，`<!-- design:section id="..." -->` 与
   `<!-- design:decision id="Dn" ... -->` 不改——实现卡 `design_refs` 按 id 指向。
2. **正文只由作者改**：`design sync` 只改文末 meta 块，正文逐字节不变。
3. **card map 是交付物**：拆解方案（卡 id / 依赖 / 写集 / AC / design refs / 伞包）
   写在 `<!-- BEGIN CARD MAP -->` 内，不是卡实体。
4. **不写实现细节**：设计文档记录判断与约束，代码级细节留给实现卡。

## 3. 校验清单（`design check --strict`）

- meta 块字段齐全（schema / design_id / status / version / content_hash / tier / cards）；
- `content_hash` 与正文一致（正文 = 最后一个 meta 块之前的全部字节）；
- `sections` / `decisions` 与正文标记一致；
- `sections` 必含 `alternatives` / `rollback` 两节（备选方案与取舍、回退方案；
  `design check --strict` 判，`meta.adopted` 的存量文档豁免）；
- card map JSON 合法、无依赖环、伞包覆盖全部卡；
- tier 降级有 `design_exception` 且 `effective < computed`。

## 4. 宿主继承（design §11）

本模板随安装器复制到宿主 `.orchd/templates/design-doc.md`，**升级时随安装器更新**
（定制请写到 `.orchd/shared/` 或 `design/` 下的宿主自有文件，不要改 shipped 模板）。

- 策略文件：`.orchd/shared/design.json`（默认由安装器仅在缺失时写入；宿主可改
  `design_dir` / `legacy_roots` / `naming` / `enforce`；`--update` 不覆盖宿主策略，
  `--force` 属显式销毁语义，会重建 `.orchd/` 并重置为默认策略）。
- 宿主已有 `design/` 设计文档在升级时不被覆盖。
- 宿主没有 `orchd` 命令时，统一用 `python .orchd/__main__.py design ...` 调用。
- 宿主没有 `docs/`、或 `legacy_roots` 为空时，`design check --host` 仍应可运行；
  `legacy_roots` 当前是**预留配置**（由后续迁移卡消费；`design adopt --legacy`
  当前仍需显式 `--path`）。
- L3 设计卡批准前必须有独立设计审查记录（`review --type spec --verdict APPROVED`），
  否则 `design approve` 以 E050 拒绝。

