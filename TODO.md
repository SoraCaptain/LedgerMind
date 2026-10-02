# TODO — Reports 页币种化

- [x] schema：TransactionSummaryByCurrency 包装
- [x] summary：按 base_currency 分组 + display_currency 折算（503/422）
- [x] monthly：series 形状 + display_currency 折算（修复 _months 未按币种过滤的 bug）
- [x] balance：currency 过滤 + display_currency 折算（保留 default_currency）
- [x] 汇率源：frankfurter 主 + open.er-api 备（TWD 覆盖），1h 缓存，单测覆盖选源/缓存
- [x] 前端：主选择器（所有/具体币种）+「折算为」下拉（默认 HKD）；所有=两表各一张全折算，具体=只显示该币种；year 改为当前年
- [x] 测试：355 passed / 6 skipped；tsc + build 通过
- [x] 真实数据冒烟：balance→HKD（含 TWD fallback）33 账户、monthly 折算、旧容器已重建（:8000 新形状验证通过）

# TODO — 云端公网部署安全加固

- [x] 修复 test_me_requires_token：conftest 全局注入 Bearer 后未剥头（test_auth_enforcement 同款 `headers={"Authorization": ""}`）
- [x] CORS 收紧：`ALLOWED_ORIGINS`（默认空 = 不挂 CORSMiddleware，同源 only；去掉 allow_credentials）+ test_cors.py 钉住默认行为
- [x] /auth/login + /auth/register 限速：`app/core/ratelimit.py` 进程内滑动窗口（右端 XFF 取 IP，见模块 docstring 信任模型），`AUTH_RATE_LIMIT_PER_MIN` 默认 10，429 + Retry-After；conftest autouse 清窗防止测试互相污染
- [x] nginx.conf `client_max_body_size 25m`（默认 1m 会让 20MB 图片上传 413）
- [x] Jetson 回归修复：signal webhook 默认关闭后 docker-compose.yml 显式 `ENABLE_SIGNAL_WEBHOOK=1`，.env.example 同步
- [x] 文档：DEPLOY_CLOUD.md §5 公网安全清单（安全组/TLS/SECRET_KEY）；AGENTS.md env 表补 4 行；.env.cloud.example 补 ALLOWED_ORIGINS
- [x] 邀请码注册：`REGISTER_INVITE_CODE`（空 = 注册关闭；constant-time 比对），注册表单加邀请码字段；测试覆盖 403/关闭/正确码
- [x] TLS：域名 ledgermind.space → `.env` DOMAIN、Caddyfile 加 HSTS、DEPLOY_CLOUD.md §5 写明 DNS A 记录 + --profile tls + 安全组关 8501 只留 80/443/22
- [x] 修复 d9ad2d8 遗留：LedgerSwitcher.tsx / ledgers.tsx 丢失 auth import（tsc 报错，编译验证通过）
- 测试：backend 366 passed / 6 skipped；frontend tsc + build 通过
