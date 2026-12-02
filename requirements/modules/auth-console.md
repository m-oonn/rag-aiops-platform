# auth-console · 鉴权与前端控制台（需求正文）

- 模块：`auth-console`，需求前缀 `REQ-AUTH-`，流程 `FLOW-AUTH`
- 基线提交：`bf789d9e4fff51b7a2c0b661046f9e5c72b6e483`
- 上游：`requirements/project-card.md`（角色与权威存储）、`requirements/_conventions.md`（ID 与 basis 规则）
- 本模块只负责：**身份怎么建立（注册/登录）、凭据怎么带（Bearer token 与 localStorage）、越权边界在哪（对象级所有权）、前端守卫管到哪一步（只判 token 是否存在）**。业务对象的增删改查语义归各业务模块；平台级中间件与 CORS 归 `platform`。
- 三态口径：本文件对每项能力分别标注**已实现 / 已启用 / 已验证**。`observed` 只证明"代码是这样写的"，不证明设计正确。

---

## 0. 一句话

系统里只有一种身份凭据：登录后拿到的一个 JWT，存前端 `localStorage`，每次请求以 `Authorization: Bearer` 带上；**后端每个受保护端点都重新验签并查库**，前端守卫只负责"没 token 就跳登录页"，不做有效性校验——所以**前端的"登录态"不等于授权**。

---

## 1. 流程 FLOW-AUTH

```mermaid
sequenceDiagram
    autonumber
    actor U as 访客
    participant FE as 前端 (Vue, 5273)
    participant LS as localStorage
    participant API as 后端 (FastAPI, 8200)
    participant DB as SQLite users 表

    rect rgb(240,245,255)
    note over U,DB: 注册（无鉴权端点）
    U->>FE: 在 /login 页点"创建账号"，填 username/email/password
    FE->>API: POST /api/v1/auth/register (JSON)
    API->>API: Pydantic 校验：email 格式、password 长度>=6、含字母、含数字
    API->>DB: 按 username 或 email 查重
    alt 已存在
        DB-->>API: 命中
        API-->>FE: 409 {"detail":"用户名或邮箱已被注册"}
    else 不存在
        API->>DB: INSERT users(password_hash = bcrypt 哈希)
        API-->>FE: 201 UserOut(id,username,email,is_active)
    end
    FE->>API: 紧接着用刚建好的账号 POST /auth/login/access-token
    FE-->>U: 按钮文案"注册并登录"，成功后直接进入工作台
    end

    rect rgb(245,255,245)
    note over U,DB: 登录（限流 5/minute，按客户端 IP）
    U->>FE: 填 username/password，点登录
    FE->>API: POST /api/v1/auth/login/access-token (URLSearchParams 表单编码)
    API->>API: 第 6 次/分钟同 IP -> 429
    API->>DB: 按 username 查用户
    alt 用户不存在或密码错
        API-->>FE: 401 {"detail":"Incorrect email or password"}
    else is_active 为假
        API-->>FE: 401 {"detail":"Inactive user"}
    else 通过
        API->>API: create_access_token(user.id)：HS256，payload={exp,sub,iat}
        API-->>FE: 200 {"access_token":"...","token_type":"bearer"}
        FE->>LS: setItem('token', ...)
        FE->>API: GET /auth/me 填 session.user（内存，不落 localStorage）
        FE->>FE: router.replace('/dashboard' 或 redirect 目标)
    end
    end

    rect rgb(255,250,240)
    note over U,DB: 每次受保护请求（前端守卫已在 beforeEach 放过）
    U->>FE: 打开任意页面
    FE->>FE: beforeEach 只判 localStorage.token 存在，不验签名/不查过期
    FE->>API: 任意 /api/v1/* 请求，带 Authorization: Bearer <token>
    API->>API: OAuth2PasswordBearer 取 token
    API->>API: jwt.decode(HS256, SECRET_KEY)
    alt 签名错/结构错/用户不存在/is_active 为假
        API-->>FE: 401 {"detail":"Could not validate credentials"}
    else 过期
        API-->>FE: 401 {"detail":"Token expired"}
    else 通过
        API->>API: 端点内再做对象级所有权校验（owner_id / created_by / user_id）
        API-->>FE: 200 业务响应
    end
    FE->>LS: 收到 401 -> removeItem('token')，跳 /login
    end
```

> 关键落差：**FLOW-AUTH 的最后一段有两次判定，第一次在中间层（验签），第二次在端点内（所有权）**。前端的"能进页面"只代表有 token 字符串，与这两次判定都无因果关系。

---

## 2. 需求正文

### REQ-AUTH-001 注册：不需要登录，四种校验，冲突统一 409

**用户预期**：任何人都能自助创建账号；失败时知道是"格式不对"还是"已被占用"，但**不该知道是用户名还是邮箱被占**。

**入口与前提**：前端 `/login` 页底部的「创建账号」按钮把同一页切到注册表单（`frontend/src/views/Login.vue:82-91` 的 `register = !register`），注册成功后**紧接着用刚建好的账号登录**（`frontend/src/views/Login.vue:17-18` 调 `/auth/register`，`:19-25` 继续调登录端点，按钮文案即「注册并登录」`:76-80`）。后端入口 `POST /api/v1/auth/register`，无鉴权（`src/api/routers/auth.py:40-41`）。

**字段与校验**：
- `username`：字符串，必填，无长度/字符集约束（模型层 `unique=True`，`src/database/models.py:7-22`）。
- `email`：`EmailStr`，格式非法由 Pydantic 拦下（422）。
- `password`：`min_length=6`（`src/api/routers/auth.py:18`）；另有 `validate_password_complexity`：缺字母报"密码必须包含至少一个字母"、缺数字报"密码必须包含至少一个数字"（`src/api/routers/auth.py:20-28`）。
- 查重按 `username == ? OR email == ?` 一次查（`src/api/routers/auth.py:42-44`）。

**正常操作与反馈**：201，返回 `UserOut`＝`id/username/email/is_active`（`src/api/routers/auth.py:34-38,40`）——**响应不含 password、不含 password_hash**。`tests/test_auth_functional.py:14-29` 对"响应中不出现密码字段"有断言。

**异常与恢复**：命中已存在 → 409，detail 固定"用户名或邮箱已被注册"（`src/api/routers/auth.py:46-50`），注释明确写"不区分用户名/邮箱已存在，防止用户枚举"。重复用户名与重复邮箱的结果**逐字相同**（`tests/test_auth_functional.py:31-43,45-56` 分别覆盖两条路径）。密码不合规 → 422，detail 是校验错误数组。

**权限**：无鉴权。任何人可调用，包括未登录访客。

**数据影响**：向 `users` 表 INSERT 一行，`password_hash` 存 **bcrypt** 哈希（`src/utils/security.py:14-18`），不存明文；`role` 默认 `"user"`，`is_active` 默认 True（`src/database/models.py:7-22`）。

**三态**：已实现 ✅；已启用 ✅；已验证 ✅（`tests/test_auth_functional.py`，非 integration 用例）。

**basis：observed**；锚点：`src/api/routers/auth.py:15-59`、`src/utils/security.py:14-18`、`frontend/src/views/Login.vue:17-18,82-91`、`tests/test_auth_functional.py:14-56`、`src/database/models.py:7-22`。

---

### REQ-AUTH-002 登录：表单换 token，唯一被限流的端点

**用户预期**：用 username + 密码换到一个凭据，之后所有请求带上它。

**入口与前提**：前端提交 `URLSearchParams`（表单编码，不是 JSON）到 `POST /api/v1/auth/login/access-token`（`frontend/src/views/Login.vue:19-25`）。后端用 `OAuth2PasswordRequestForm` 解析，**字段名是 `username` 而不是 email**——但错误文案里写的是 email（`src/api/routers/auth.py:69`），属文案与实现不一致。

**字段与校验**：仅 username / password 两个表单字段。无格式前置校验（前端也不做，`frontend/src/views/Login.vue:13-25` 直接提交）。

**正常操作与反馈**：200，返回 `{"access_token": <JWT>, "token_type": "bearer"}`（`src/api/routers/auth.py:61-76`）。JWT 由 `create_access_token(user.id)` 签发：`ALGORITHM="HS256"`，payload 恰为 `{"exp", "sub": str(user.id), "iat"}`，`exp = now + ACCESS_TOKEN_EXPIRE_MINUTES`（默认 480 分钟＝8 小时，`src/settings.py:20`）（`src/utils/security.py:20-31`）。`tests/test_auth_functional.py:58-70` 断言 `token_type == "bearer"` 且解出的 `sub == str(user.id)`。

**异常与恢复**：
- 用户不存在或密码错 → 401 "Incorrect email or password"（`src/api/routers/auth.py:69`）。
- `is_active` 为假 → 401 "Inactive user"（`src/api/routers/auth.py:71`）。`tests/test_auth_functional.py:80-98` 覆盖。
- 同 IP 每分钟第 6 次 → **429**（`src/api/routers/auth.py:62` 唯一一处 `@limiter.limit("5/minute")`，`src/utils/rate_limit.py:8-9` 按 `get_remote_address` 计数）。全仓只此一个端点被限流。
- 前端失败时把 `request()` 抛出的错误信息写入 `error`，由 `:75` 的 `field-error` 行内展示（`frontend/src/views/Login.vue:38-39`）。

**权限**：无鉴权（不需要已有 token 才能登录）。

**数据影响**：只读 users 表，无写入。**不写 Cookie、不写 HttpOnly 会话**——后端全程无 `Set-Cookie`。

**三态**：已实现 ✅；已启用 ✅；已验证 ✅（登录成功/失败/停用三态有测试；429 限流本轮未跑实证，只核实了装饰器与唯一性）。

**basis：observed**；锚点：`src/api/routers/auth.py:61-76`、`src/utils/security.py:20-31`、`src/utils/rate_limit.py:8-9`、`src/settings.py:20`、`frontend/src/views/Login.vue:13-43`、`tests/test_auth_functional.py:58-98`。

---

### REQ-AUTH-003 凭据携带：只存 localStorage，只走 Authorization 头

**用户预期**：刷新页面不用重新登录。

**入口与前提**：登录成功后前端只写一个键：`token`（JWT 原文）（`frontend/src/views/Login.vue:26`）。用户名等展示信息不再落 `localStorage`，改为登录后调 `GET /auth/me` 存进内存里的 `session.user`（`frontend/src/views/Login.vue:27-28`、`frontend/src/lib/session.js:7-19`；顶栏读取 `frontend/src/App.vue:84-87`）。

**字段与校验**：
- 统一入口：`request()` 从 `localStorage.getItem("token")` 读值，非空即写 `Authorization: Bearer <token>`（`frontend/src/lib/api.js:15-16`）。全站请求（页面数据、SSE、上传、下载、预览）都走这个入口，**没有 axios 实例**。
- SSE 走 `stream()`，同样在 `frontend/src/lib/api.js:57-94` 内注入同一套头；el-upload 场景通过 `request()` 提交，不再自己算 header（`frontend/src/views/KnowledgeDetail.vue:101-129`）。

**正常操作与反馈**：所有请求自带凭据，用户无感。

**异常与恢复**：收到 401 时 `request()` 删 `token` 并派发 `session-expired`（`frontend/src/lib/api.js:41-44`），由 `App.vue:34-35` 的监听器跳 `/login`；`/login` 自身的 401 不清理（`:41` 的 `!path.includes("login")` 保护）。`frontend/src/lib/api.test.js:34-61` 对 401 与 500 两态都有断言（500 不删 token 不跳转）。

**权限**：token 一旦泄露等价于账号被盗用直到过期。`ACCESS_TOKEN_EXPIRE_MINUTES` 默认 480 分钟，期间无法吊销。

**数据影响**：`localStorage` 只有 `token` 一个键（诊断历史另按用户分键存放，见 aiops 模块）；**这是 XSS 可知的持久凭据**（同源脚本可读）。后端无 cookie、无 CSRF token——安全模型完全依赖"不出现 XSS"。

**三态**：已实现 ✅；已启用 ✅；已验证 ✅（`frontend/src/lib/api.test.js:10-32`、`frontend/src/views/Login.vue:26-28`）。

**basis：observed**；锚点：`frontend/src/views/Login.vue:26-28`、`frontend/src/lib/session.js:7-23`、`frontend/src/lib/api.js:10-55`、`frontend/src/lib/api.js:15-16`、`frontend/src/lib/api.js:57`、`frontend/src/views/KnowledgeDetail.vue:6`、`src/settings.py:20`。

---

### REQ-AUTH-004 后端每次请求重验：验签 + 查库 + is_active

**用户预期**：token 过期或账号被停用后，旧 token 立刻失效。

**入口与前提**：`oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login/access-token")`（`src/api/dependencies.py:10`），`get_current_user` 作为受保护端点的依赖（`src/api/dependencies.py:12`）。

**字段与校验**：`jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])`（`src/api/dependencies.py:19`）→ 取 `payload["sub"]` → 转 int 查 users 表 → 校验 `is_active`。

**正常操作与反馈**：返回 ORM `User` 对象，端点继续用它做所有权判定。

**异常与恢复**：**三类失败都走 401，detail 不同**：
- 过期 → "Token expired"（`src/api/dependencies.py:24-28`）。
- 签名错/结构错/sub 无法转 int/用户不存在 → "Could not validate credentials"（`src/api/dependencies.py:15-20,33-36`）。
- `is_active` 为假 → 同一句 "Could not validate credentials"（`src/api/dependencies.py:35-36`）——**停用与伪造在响应上不可区分**，这是有意的收敛。

**权限**：这是唯一的身份判定入口。**无 token 时 OAuth2PasswordBearer 直接 401**，不进业务代码（`tests/test_health.py:16-19`、`tests/test_aiops_auth.py:12` 覆盖）。

**数据影响**：每次受保护请求一次 users 查询（无缓存）。

**三态**：已实现 ✅；已启用 ✅；已验证 ✅（`tests/test_security.py:13-58` 六条 JWT 用例：未来时间、窗口内、sub 为字符串、过期被拒、被篡改被拒、错密钥被拒）。

**basis：observed**；锚点：`src/api/dependencies.py:10-36`、`tests/test_security.py:13-58`、`tests/test_health.py:16-26`、`tests/test_aiops_auth.py:12`。

---

### REQ-AUTH-005 前端守卫：只判 token 是否存在，另加 session 加载与管理员拦截

**用户预期**：没登录时访问内部页面会被送去登录页。

**入口与前提**：`router.beforeEach`（`frontend/src/router.js:119-129`）分四步：`meta.public` 直接放行 → 无 `localStorage.token` 则跳 `/login?redirect=...` → `await session.load()` 失败同样跳 `/login` → `meta.admin` 且非 admin 则送 `/dashboard`。

**字段与校验**：守卫**不解析 JWT、不查 `exp`**，token 只做存在性判断；但它随后调 `session.load()` 请求 `/auth/me`，等于把有效性校验交给了后端（`frontend/src/lib/session.js:7-19`）。所以随便写的字符串会过守卫，随即被 `/auth/me` 的 401 打回登录页。

**正常操作与反馈**：13 条路由中除 `/login`（`meta.public`）与 `/` 重定向外，11 条页面都需要登录（`frontend/src/router.js:36-116`）。

**异常与恢复**：真正的"踢回登录"由 401 清理 + `session-expired` 事件完成（REQ-AUTH-003），守卫只负责第一道门。

**权限**：**守卫是体验层的，不是安全层的**。绕过它（手工往 localStorage 写任意非空值）只会被 `/auth/me` 的 401 弹回，拿不到任何越权数据——因为授权在后端（REQ-AUTH-006）。

**数据影响**：无。

**三态**：已实现 ✅；已启用 ✅；已验证（部分）：**守卫本身没有前端单测**（现前端测试无 App.test.js / Login.test.js）。

**basis：observed**；锚点：`frontend/src/router.js:119-129`、`frontend/src/router.js:36-116`、`frontend/src/lib/api.js:41-44`、`frontend/src/lib/session.js:7-19`。

---

### REQ-AUTH-006 对象级越权边界：四个域，四条不同策略

**用户预期**：看不到、改不了、删不了别人的东西。

**入口与前提**：四类资源各有独立的判定实现，**没有统一抽象**：

1. **知识库 / 文档**：按 `owner_id`。文档删除走 `DELETE /api/v1/monitor/tasks/{task_id}`，`kb.owner_id != current_user.id` → 403 "Not authorized"（`src/api/routers/monitor.py:116-127`）。
2. **评测任务**：`_check_task_ownership(task, current_user, db)`——任务关联了 kb 就用 `kb.owner_id`，没关联 kb 就用 `task.created_by`（`src/api/routers/evaluation.py:27-41`），在 8 个写操作点上调用（`src/api/routers/evaluation.py:347,397,414,429,449,471,511,524`）；列表查询直接按所有者过滤（`src/api/routers/evaluation.py:495-496`）。
3. **对象存储**：命名空间隔离。`_user_prefix(user)` 固定返回 `user_{id}`（`src/api/routers/storage.py:18-20`），`_safe_object_name` 把 `..` 删掉、前导 `/` 剥掉、**他人 `user_` 前缀剥掉后重建自己的前缀**（`src/api/routers/storage.py:23-40`），`GET /files` 忽略前端传入的 prefix（`src/api/routers/storage.py:53-55`）。
4. **AIOps 诊断**：`_owned_run(thread_id, user)`——thread_id 先过正则 `[A-Za-z0-9_.-]{1,64}`，不符 400；run 不存在**或不属于自己**统一 404 "诊断不存在"（`src/api/routers/aiops.py:123-129`），用 404 而非 403 避免暴露存在性。

**字段与校验**：原始证据多一层角色门。`/evidence` 返回 `can_read_raw = role in {"admin","auditor"}`（`src/api/routers/aiops.py:184-190`）；单条证据对非审计员 `row.pop("raw_ref")`（`src/api/routers/aiops.py:193-205`）。注意 `role` 默认 `"user"`，**没有代码路径自动授予 admin/auditor**（`src/database/models.py:7-22`）。

**正常操作与反馈**：所有者操作全部成功；非所有者得到 403（monitor/evaluation）或 404（aiops）或"被改写到自己命名空间"（storage）。

**异常与恢复**：storage 的"改写"策略意味着越权访问不会报错，而是**访问到自己的同名对象或 404**——`tests/test_storage_security.py:32-100` 有九条针对 `_safe_object_name` 的用例（路径穿越、他人前缀、多重 payload）。

**权限**：这是本系统真正的授权层。**注意三种失败码不一致（403/404/静默改写）**，属于实现现状而非设计文档化的决定。

**数据影响**：越权尝试不产生写入。

**三态**：已实现 ✅；已启用 ✅；已验证（部分）：storage 与 aiops 有单测（`tests/test_storage_security.py`、`tests/test_aiops_auth.py`），monitor 与 evaluation 的对象级判定本轮**未见专门单测**。

**basis：observed**；锚点：`src/api/routers/monitor.py:108-130`、`src/api/routers/evaluation.py:27-41,495-496`、`src/api/routers/storage.py:18-55`、`src/api/routers/aiops.py:123-129,184-205`、`tests/test_storage_security.py:32-100`、`src/database/models.py:7-22`。

---

### REQ-AUTH-007 没有登出、续期、改密、找回

**用户预期**（现实）：点"退出登录"能登出；token 快到期时能续；忘了密码能找回。

**入口与前提**：
- 退出登录：`frontend/src/App.vue:26-29` 的 `logout()` 调 `session.logout()`（删 `token`、清 `session.user`，`frontend/src/lib/session.js:20-23`）再 `router.replace('/login')`。**不发任何后端请求**，所以 token 在服务端仍然有效直到 `exp`。
- 续期 / 改密 / 找回：后端**没有** `/logout`、`/refresh`、`/change-password`、`/reset-password` 任何端点；`src/api/routers/auth.py` 全文只有 register / login / me / users / role 五个路由（`src/api/routers/auth.py:50,71,95,104,112`）。`/me` 存在但只用于回显当前用户，不属于续期能力。
- 校验：`src/api/dependencies.py:10-36` 无 refresh 分支，`src/utils/security.py:20-31` 只签一种 token。

**正常操作与反馈**：退出登录在体验上成功（界面回到登录页），在安全上**不撤销凭据**。

**异常与恢复**：用户忘记密码时**没有任何自助恢复路径**；只能由持有数据库的人改库。

**权限**：无。

**数据影响**：无。

**三态**：已实现（退出登录的 UI 行为）✅；**未实现**（后端撤销、refresh、改密、找回）❌；已验证（部分）✅（`frontend/src/lib/api.test.js:34-61` 覆盖 401 清凭据，但无登出行为测试）。

**basis：observed**；锚点：`frontend/src/App.vue:26-29`、`frontend/src/lib/session.js:20-23`、`src/api/routers/auth.py:50,71,95,104,112`、`src/utils/security.py:20-31`、`src/api/dependencies.py:10-36`。

---

### REQ-AUTH-008 控制台骨架：13 条路由、12 个导航项（3 组）、按角色隐藏管理员入口

**用户预期**：登录后是一个统一左侧导航 + 顶栏的控制台；只有登录页隐藏外壳。

**入口与前提**：`frontend/src/App.vue:38` 用 `v-if="route.meta.public"` 决定渲染裸页面还是 `/login` 以外的外壳；`/login` 的路由 meta 是 `{ public: true }`（`frontend/src/router.js:38-42`），**没有 `/register` 路由，也没有 `isLoginPage` 这种路径字符串判定**。导航来自 `frontend/src/router.js:4-32` 的 `navigation` 常量，共 3 组 12 项：工作空间（工作台/故障诊断/最近诊断/知识问答）、知识与应用（知识库/助手/智能体/效果评测）、系统管理（文档任务/文件管理/运行状态/用户管理）。

**字段与校验**：

**角色可见性（新）**：`App.vue:10-17` 的 `groups` computed 过滤掉 `item.admin && session.user?.role !== "admin"` 的项，所以「用户管理」只对 admin 可见；路由层再挡一次（`frontend/src/router.js:128` 非 admin 访问 `meta.admin` 路由重定向 `/dashboard`）。

**已修复的历史裂缝**：
- 旧「`App.vue` 判定 `/register` 死分支」：新外壳按 `meta.public` 判定，`/register` 相关代码已整体消失。
- 旧「下载/预览不带 Authorization → 必然 401」：`frontend/src/views/Storage.vue:75-98` 已改为 `request(..., { blob: true })` 取 blob 后由 `downloadBlob` 落盘 / `<FilePreview>` 在页内渲染，鉴权头由 `frontend/src/lib/api.js:15-16` 统一注入。
- 旧「删除队列任务传 task_id 导致 400」：`frontend/src/views/Tasks.vue:76-117` 传的是 `row.doc_id` / 选中的 doc_id 列表，与后端 `int(task_id)` 可解析的类型一致。

**正常操作与反馈**：仪表盘聚合四个来源（知识库列表、前 10 个知识库的文档、monitor 统计、评测任务），任一失败该指标显示 '—'（`frontend/src/views/Dashboard.vue:120-151`）；依赖面板取 `/health/dependencies` 映射成"正常/降级/不可用"（`frontend/src/views/Dashboard.vue:105-113,153-173`）。

**异常与恢复**：登录态失效由 `frontend/src/lib/api.js:41-44` 统一跑回登录页；未知路径落到 `NotFound.vue`（`frontend/src/router.js:111-115`）。

**权限**：控制台按角色隐藏管理员入口（见上），其余页面所有 role 共用。

**数据影响**：无。

**三态**：控制台骨架已实现 ✅ / 已启用 ✅；已验证（部分）：`frontend/src/views/Dashboard.test.js` 覆盖仪表盘聚合，`frontend/src/lib/api.test.js` 覆盖 401 回登录；**导航按角色过滤没有前端单测**。

**basis：observed**；锚点：`frontend/src/App.vue:10-17,26-35,38`、`frontend/src/router.js:4-32,36-116,119-129`、`frontend/src/views/Tasks.vue:76-117`、`frontend/src/views/Storage.vue:75-98`、`frontend/src/lib/api.js:15-16,41-44`、`frontend/src/views/Dashboard.vue:105-173`、`frontend/src/views/Login.vue:1-109`。

---

## 3. 三态汇总（本模块）

| 能力 | 已实现 | 已启用 | 已验证 |
|---|---|---|---|
| 自助注册（201，统一 409） | 是 | 是 | 是（`tests/test_auth_functional.py:14-56`） |
| 密码复杂度（≥6、含字母、含数字） | 是 | 是 | 是（`tests/test_auth_functional.py:14-29`、`tests/test_security.py:102-140`） |
| bcrypt 哈希存储（无明文） | 是 | 是 | 是（`tests/test_auth_functional.py:100-103`） |
| 登录签发 HS256 JWT（exp/sub/iat） | 是 | 是 | 是（`tests/test_auth_functional.py:58-70`、`tests/test_security.py:13-58`） |
| 登录限流 5/minute（全仓唯一） | 是 | 是 | 否（仅核实装饰器与唯一性） |
| 停用账号拒登（401 Inactive user） | 是 | 是 | 是（`tests/test_auth_functional.py:80-98`） |
| 每请求重验 token（验签+查库+is_active） | 是 | 是 | 是（`tests/test_security.py`、`tests/test_health.py:16-26`） |
| token 存 localStorage、走 Authorization 头 | 是 | 是 | 是（`frontend/src/lib/api.test.js:10-32`、`frontend/src/views/Login.vue:26-28`） |
| 前端路由守卫（只判存在 + 加载 session + admin 拦截） | 是 | 是 | 否（无前端单测） |
| 401 全局回登录（fetch 统一入口） | 是 | 是 | 是（`frontend/src/lib/api.test.js:34-61`） |
| 知识库/文档 owner_id 校验 | 是 | 是 | 否（未见专门单测） |
| 评测任务双重所有权（kb.owner_id 或 created_by） | 是 | 是 | 否（未见专门单测） |
| 对象存储前缀隔离 | 是 | 是 | 是（`tests/test_storage_security.py:32-100`） |
| AIOps 诊断 user_id 隔离（404 不泄露存在性） | 是 | 是 | 是（`tests/test_aiops_auth.py`） |
| 原始证据 role 门（admin/auditor） | 是 | 是 | 否（无 role 赋值路径，无从验证） |
| 后端登出 / refresh / 改密 / 找回 | **否** | — | — |
| 前端"退出登录"（仅清本地 + 清 session.user） | 是 | 是 | 否 |
| 按角色隐藏管理员导航 | 是（`App.vue:10-17` 过滤 `item.admin`） | 是 | 否（无前端单测） |
| `/register` 独立路由 | **否**（注册是 `/login` 页内切换，`Login.vue:82-91`） | — | — |
| 监控页下载/预览带凭据 | 是（`Storage.vue:75-98` fetch + blob） | 是 | 否 |

---

## 4. 未决与缺口（汇总到 `specs/questions.md`）

1. **登出只清本地，服务端 token 仍有效**：`frontend/src/App.vue:26-29` + `frontend/src/lib/session.js:20-23` 不发请求；无 `/logout` 端点。要不要引入黑名单/短 token？属设计决定。
2. **无 refresh**：480 分钟到期即需重新登录，前端无任何续期或临期提醒。
3. **无改密与找回**：忘记密码无自助路径，运维需直接改库。
4. **token 存 localStorage 的 XSS 面**：无 HttpOnly cookie 方案，无 CSP 头（安全头里没有 CSP，见 `src/main.py:223-230`）。
5. **三种越权失败码不一致**：monitor/evaluation 用 403、aiops 用 404、storage 静默改写到自己命名空间。是否统一未定。
6. **`role` 无授予路径**：`admin/auditor` 无接口可设，证据原文读取能力实际不可达（除非直接改库）。
7. **登录错误文案写 email、字段其实是 username**：`src/api/routers/auth.py:69`。
8. **~~`App.vue` 的 `/register` 死判定~~**：已于前端重构中消失（新外壳按 `route.meta.public` 判定），保留此条仅作历史记录。
9. **~~监控页下载/预览不带 Authorization → 必然 401~~**：已修复，`frontend/src/views/Storage.vue:75-98` 改为 fetch + blob，鉴权头由 `frontend/src/lib/api.js:15-16` 注入。
10. **~~监控页删除任务传 `task_id`、后端强制 int~~**：现传 `row.doc_id`（`frontend/src/views/Tasks.vue:76-117`），与后端 `int()` 可解析类型一致。
11. **前端守卫无单测**：`frontend/src/router.js:119-129` 的三条分支（无 token / session.load 失败 / 非 admin 访问 admin 路由）没有测试覆盖。
12. **`ACCESS_TOKEN_EXPIRE_MINUTES` 默认 480 是否合适**：注释写"8 小时，平衡可用性与安全"，但配合"无 refresh、无法吊销"，实际是长窗口。

---

## 5. 参考锚点清单

**后端鉴权核心**
- `src/api/routers/auth.py:15-28`（UserCreate 与密码复杂度）
- `src/api/routers/auth.py:40-59`（register，统一 409）
- `src/api/routers/auth.py:61-76`（login，唯一限流配额）
- `src/api/dependencies.py:10-36`（OAuth2PasswordBearer + jwt.decode + is_active）
- `src/utils/security.py:7-31`（HS256、bcrypt、payload exp/sub/iat）
- `src/utils/rate_limit.py:8-9`（唯一 Limiter）
- `src/settings.py:19-20`（SECRET_KEY 与 token 有效期）
- `src/database/models.py:7-22`（users 表列与 role/is_active 默认值）

**对象级授权**
- `src/api/routers/monitor.py:108-130`（文档删除 owner_id 403）
- `src/api/routers/evaluation.py:27-41`（`_check_task_ownership` 双分支）
- `src/api/routers/evaluation.py:495-496`（列表按所有者过滤）
- `src/api/routers/storage.py:18-55`（前缀隔离与前缀忽略）
- `src/api/routers/storage.py:62-63,98-99`（下载/预览需鉴权——与前端冲突点）
- `src/api/routers/aiops.py:123-129`（thread_id 正则 + 404 不泄露）
- `src/api/routers/aiops.py:184-205`（can_read_raw 与 raw_ref 剥离）

**前端控制台**
- `frontend/src/router.js:36-129`（13 条路由 + navigation 三组 + beforeEach）
- `frontend/src/lib/api.js:10-55`（请求统一入口：注入 Bearer、401 处理）
- `frontend/src/lib/api.js:15-16`（token 读取与 Authorization 头）
- `frontend/src/lib/api.js:57-94`（SSE 也走同一入口）
- `frontend/src/lib/session.js:5-23`（session.user / load / logout）
- `frontend/src/views/Login.vue:13-43`（登录/注册共用 submit）
- `frontend/src/App.vue:10-17,26-35,38`（导航按角色过滤、登出、public 判定）
- `frontend/src/views/Tasks.vue:76-117`（按 doc_id 删除）
- `frontend/src/views/Storage.vue:75-98`（fetch + blob 下载/预览）
- `frontend/src/views/Dashboard.vue:105-173`（控制台首屏聚合与依赖面板）
- `frontend/src/lib/api.js:31`（`/api/v1` 前缀来源）

**测试**
- `tests/test_auth_functional.py`（注册/登录/停用/哈希）
- `tests/test_security.py:13-58,102-140,171-192`（JWT、密码、CORS）
- `tests/test_storage_security.py:32-100`（`_safe_object_name` 九例）
- `tests/test_aiops_auth.py`（无 token 401 / 有 token 200）
- `frontend/src/lib/api.test.js`（token 注入、401 清凭据、SSE 跨 chunk 解析）
- 前端无 Login.test.js / App.test.js —— 登录表单与导航结构目前只有人工核对，没有自动化测试
