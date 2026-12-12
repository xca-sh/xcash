## 核心要求

- 必须中文交流

## 项目概述

- Xcash, 基于 Django 的开源企业级加密货币金融网关，支持支付、充币，支持多商户与多项目管理。
- 使用 uv 进行环境管理，本地调试使用 uv run 运行 python 命令。
- Address 模型私钥仅存在于内部系统，不可能在系统外发送交易，所以 evm 类型的 nonce 在每个 chain 严格从 0 逐一递增。
- 当前 admin theme 用的是 django-unfold，admin 页面开发要遵循 UI 风格统一。
- 本地通过 docker-compose.dev.yml 拉起数据库、redis、测试链的服务。
- 生成的 docs 文件统统不纳入 git。
- commit 信息用中文写，同时在尾部标注本次代码开发使用的模型信息
- 按下方「提交前检查」完成验证并全部通过后自动 commit，无需再询问。只提交本轮改动，不 push。
- 尽量在 main 分支进行开发
- 项目兼容易支付 V1 接口，文档地址：https://pay.v8jisu.cn/doc_old.html
- `xcash-saas` 是 xcash 加密货币支付网关的 SaaS 商业化层；xcash 是区块链引擎。
- **xcash 仓库**：`/Users/void/PycharmProjects/xcash`（本项目，Django 5.2）
- **xcash-saas 仓库**：`/Users/void/PycharmProjects/xcash-saas`（Django 5.2 + DRF）

## 提交前检查（强制）

- 每次提交前（含自动提交），必须先读取本仓库当前 `.github/workflows/` 下的工作流。按目标分支、事件、路径过滤和任务条件确定适用的检查，以最新工作流为准。跨仓库改动要分别核对和执行。
- 按 `.github/workflows/ci.yml` 判断 `main` 推送是否触发 CI 时，须将未推送的本地提交和本次改动一起考虑。只有全部变更均匹配 `paths-ignore` 才可跳过。向 `main` 发起的 PR 没有该路径豁免。
- 触发 CI 时必须完成以下四组检查。
  - **全仓库静态检查**先运行 `uv sync --group dev --locked`，再依次执行 `uv run ruff check --output-format=github .`、`uv run black --check --diff .`、`PYTHONPATH=xcash uv run lint-imports`。**Black 是唯一的 Python 格式化器，禁止使用 `ruff format`。**
  - **后端检查**使用隔离的 PostgreSQL 和 Redis，按各步指定的 Django 设置和测试占位值执行 `uv run python manage.py makemigrations --check --dry-run`、`./scripts/dev-lint-migrations.sh`、`uv run pytest -q --create-db`、`uv run python manage.py check --deploy`。
  - **前端检查**在 `pay-fronted/` 中依次执行 `pnpm install --frozen-lockfile`、`pnpm lint`、`pnpm build`。
  - **镜像检查**在仓库根目录执行 `docker buildx build --platform linux/amd64 -f ./compose/production/django/Dockerfile --target python-run-stage --output=type=cacheonly .`。
- 对最终待提交内容执行全部适用检查，遵循工作流指定的工具版本、依赖锁文件、工作目录、环境和命令。不得用局部测试、其他工具或旧结果替代。检查后又改了文件，须重跑受影响的检查。
- 必需检查失败、漏跑或受阻时不得自动提交。先修复并复查，仍受阻时说明未通过的步骤和原因。汇报时区分本地检查、按工作流明确跳过的项目和 GitHub 实际运行结果。
- 提交前只执行验证步骤，不登录镜像仓库、不推送代码或镜像、不发布或部署。

## 测试要求

- 只为核心业务逻辑、状态流转、并发安全、金额计算、外部接口异常处理等“行为正确性”编写测试。
- 不为纯配置数值、资源档位、展示文案这类“具体取值”写测试；这类规则以 README 或部署文档为准。只有当配置解析、非法值校验、环境变量覆盖、权限边界或业务行为会被影响时，才补行为测试。
- 对配置名、常量名、枚举值、资源档位名称这类不改变业务逻辑的替换，只同步已有测试中的旧名称或旧取值，不为了证明新名称存在、旧名称失效而新增测试；此约束优先于通用 TDD 流程。
- 对纯展示层改动，默认不写测试，包括但不限于：admin 列表列是否显示、字段顺序、文案展示、readonly_fields
  配置、help_text、verbose_name 这类不影响业务逻辑的变更。
- 如果某个后台展示配置会直接影响业务操作结果、权限边界或安全性，才允许为其补测试，并需要在说明中明确测试价值。
- 避免为低价值、易碎的界面配置测试增加维护成本。

## 编码要求

- 功能设计要符合第一性原理，不要过度设计
- 核心业务逻辑需有完整的逻辑注释，关键的代码与逻辑必须写对应的单元测试
- 永远不要在智能合约（Solidity/TVM 等）里乱加注释：合约源码保持精简、靠清晰命名自解释，不堆砌解释性注释。此条针对智能合约，优先于上一条“核心业务逻辑需有完整的逻辑注释”。
- 保证代码的逻辑清晰，人类可读性高
- 所有外部 API 调用（区块链节点等）必须有异常处理和超时设置
- 方法名不要以_开头
- 本项目所有 Django/DRF API 端点一律使用不带尾部 / 的 URL：禁止定义、生成、文档化或请求带 / 结尾的路由，并始终保持 APPEND_SLASH=False、DRF router 的 trailing_slash=False。

## 多语言要求

- 标准支持语言按顺序为：**中文、英语、俄语**。所有语言列表（`LANGUAGES`、unfold 语言切换、支付页语言下拉框）、README 顶部语言切换链接都按此顺序排列。
- 语言选择优先级（后台与支付页一致）：手动选择 → 浏览器语言（按偏好顺序取第一个支持的）→ 都不支持时回退英文。后台由 `common.middlewares.XcashLocaleMiddleware` 实现；完全不带 `Accept-Language` 的请求（如商户服务端调 API）回退 `LANGUAGE_CODE`，保持 `zh-hans`。
- 新增或修改用户可见文案时，三种语言必须同步补齐，不允许只改中文或只改中英：
  - 后台：源码用中文 `gettext`，改完运行 `makemessages -l zh_Hans -l en -l ru --no-obsolete`，三个 `locale/*/LC_MESSAGES/django.po` 不得残留空译文或 `fuzzy`（fuzzy 不会被 compilemessages 编译，等于未翻译）；可用 `msgfmt --statistics` 检查。
  - 第三方后台文案（django-unfold）：`locale_vendor/` 下的 zh_Hans 与 ru 两份手工维护，新增条目两份同步。
  - 支付页：`pay-fronted/src/locales/` 的 `zh.json`、`en.json`、`ru.json` key 集合必须完全一致，改完运行 `scripts/build-pay-fronted.sh`。
- 文档：`README.md` / `README.en.md` / `README.ru.md` 三份内容保持一致；`API.md` 改动时同步更新 `API.ru.md`。
- 新增非标准语言需先确认，不随贡献 PR 直接收入。

## 迁移要求

- **收窄数据合法域的任何 DB 操作**（新增 NOT NULL 字段、把已有字段改为 NOT NULL、新增 UNIQUE / unique_together / CHECK / FK 约束、收紧字段长度或枚举范围等），必须在**同一迁移或前置迁移**中用 `RunPython` 按**确定性、幂等**的规则把存量数据归一化到满足新约束的形态，再执行收窄操作。归一化规则要写在 RunPython 函数 docstring 里，说明对冲突数据的处理方式（回填值 / 去重判据 / 删孤儿等），便于运维事后排查。
- 因为 `django-migration-linter` 看不到 `RunPython` 的回填/清洗语义，会把这类迁移的收窄步骤判为 `NOT_NULL` / `UNIQUE` 等违规：必须在该迁移文件里插入 `IgnoreMigration()`（`from django_migration_linter.operations import IgnoreMigration`）做**定点豁免**，并在 operations 上方写注释说明“已通过 RunPython 归一化，故安全”。禁止用全局排除规则或调低 linter 等级绕过。
- 因为上一条要求迁移文件在模块顶层 `from django_migration_linter.operations import IgnoreMigration`，`django-migration-linter` 必须放在 `pyproject.toml` 的 `[project].dependencies` 主依赖里（而非 `dev` group），否则 production 镜像不装该包，`migrate` 加载迁移模块即 `ModuleNotFoundError`。该包仅在 dev settings 才加入 `INSTALLED_APPS`，production 装而不启用，运行时无副作用。
- **如果某个约束没有可以默认接受的归一化规则**（典型如 UNIQUE 冲突无法机械判定保留谁、FK 孤儿删了会丢业务数据），**禁止在该迁移直接加约束**。改用一版只做“标记/旁路冲突行 + 日志告警”的过渡迁移让运维人工处理，下一版再加约束；或把约束降级为应用层校验，从源头掐住新增冲突，等存量自然消化。
- `RunPython` 的反向函数若无法真实还原数据，要写明确说明原因的 no-op，而不是留空或抛异常。
- 新建表（首次迁移）内的 NOT NULL / UNIQUE 等约束、以及带常量 default 的新增列，不在此约束之列。

## 安全要求

- 金融操作必须防止并发竞争（使用 select_for_update 或其他有效措施），并且保证数据安全、一致
- 敏感日志不得记录私钥相关信息
