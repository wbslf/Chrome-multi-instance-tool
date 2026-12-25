# Chrome 多开 · 隔离控制台

> 一键启动多个**彼此完全隔离**的 Chrome 窗口（独立 `--user-data-dir`），Cookie、localStorage、IndexedDB、缓存、登录态互不共享。适合同时登录多个账号、做无痕对比测试、做前端多身份调试。

![界面预览](docs/screenshot.png)

## 功能

- **一次开多个独立会话**：窗口数量 1 ~ 12 可调（快捷 2/3/4/6/9/12），每个窗口一个独立的浏览器 profile，彼此看不到对方的 Cookie 和登录态。
- **两种会话模式**
  - **全新无痕**：基于 [`@lvntd/alterego`](https://www.npmjs.com/package/@lvntd/alterego) 的 `ego swarm`，每个窗口再叠加 `--incognito`，每批启动都是全新的身份，关窗不留痕迹。
  - **保留登录态**：复用固定会话目录 `%LOCALAPPDATA%\ChromeIsolator\persist\session-N`，关闭窗口后重新打开仍是原来的账号；每个窗口对应一个「槽位」，互不串号。
- **随时追加窗口**：不用先关掉已有窗口。无论哪种模式，开着窗口时直接再点「启动」，新窗口都会自动拿到新的独立会话目录，不会挤进已有窗口的会话。
- **自动平铺**：按屏幕分辨率自动把窗口排成网格，分辨率可手动指定；也可关闭平铺。
- **多种浏览器**：Chrome / Edge / Brave / Vivaldi，只列出本机已安装的。
- **一键清理**：回收所有会话目录占用的磁盘空间。
- **本地服务，无依赖**：Python 标准库实现的本地 HTTP 服务，只监听 `127.0.0.1`，不联网、不上传数据。

## 界面

打开 `start.bat` 后会自动在浏览器里打开控制台（`http://127.0.0.1:8790/`）：

| 区域 | 说明 |
| --- | --- |
| 窗口数量 | 本次要启动的窗口个数，也可以直接点快捷数字 |
| 目标网址 | 每个窗口打开同一个网址；可省略协议（`baidu.com` 会自动补全） |
| 会话模式 | 全新无痕 / 保留登录态，见上文 |
| 浏览器 / 窗口平铺 / 平铺分辨率 | 选择浏览器、是否自动网格排列、网格按多大分辨率计算 |
| 启动 | 立即启动；之后随时可以再点一次追加窗口 |
| 清理临时会话目录 | 删除所有会话目录（含保留登录态的账号数据） |
| 退出工具 | 停止本地服务并关闭控制台 |

界面顶部会显示环境状态：`alterego 已就绪`、`Node v22.x.x`、`Google Chrome 可用`。如果有红色标签，按下面的「环境要求」检查。

## 环境要求

| 依赖 | 说明 |
| --- | --- |
| Windows 10/11 | 目前只支持 Windows（依赖 Win32 API 检测屏幕和窗口） |
| Python 3.8+ | 只用标准库，**无需 pip install**。需在 PATH 中（`python` 或 `pythonw`） |
| Node.js >= 20 | 「全新无痕」模式依赖 alterego，需要 Node 20 及以上 |
| 浏览器 | 已安装 Chrome / Edge / Brave / Vivaldi 中任意一个 |
| [alterego](https://www.npmjs.com/package/@lvntd/alterego) | 仅「全新无痕」模式需要，安装方式见下 |

### 安装 alterego

```bash
npm install -g @lvntd/alterego --registry=https://registry.npmjs.org/
```

> 注意：`@lvntd/alterego` 在国内镜像（npmmirror）上没有同步，必须显式指定官方 registry。
> 「保留登录态」模式不依赖 alterego，只用 Node 以外的环境即可运行。

> 小提示：如果你的 PATH 里 Node 版本低于 20，工具会自动在常见安装位置（nvm、Volta、scoop、`C:\Program Files\nodejs`、`~/.workbuddy/binaries/node` 等）寻找更高版本的 `node.exe`；也可以用环境变量 `ALTEREGO_CLI` 指定 `alterego/dist/cli.js` 的完整路径。

## 快速开始

1. 按「环境要求」装好 Python、Node.js 和 alterego。
2. 双击 `start.bat`。
3. 浏览器会自动打开控制台页面。
4. 选好窗口数量和网址 → 点「启动」。

也可以直接用命令行启动服务端：

```bat
python server.py
```

可选环境变量：

| 变量 | 作用 |
| --- | --- |
| `CHROME_ISOLATOR_NO_BROWSER=1` | 启动服务时不自动打开控制台页面 |
| `ALTEREGO_CLI=完整路径` | 手动指定 alterego 的 `cli.js` |

## 目录结构

```
chrome-multi-session/
├─ start.bat          # 双击启动（无控制台窗口方式启动本地服务）
├─ server.py          # 本地 HTTP 服务：参数校验、启动/清理浏览器、环境探测
├─ panel.html         # 控制台界面（单文件，无外部依赖）
├─ docs/screenshot.png
├─ .gitignore
└─ LICENSE            # MIT
```

运行时会在以下位置生成数据（均可用界面上的「清理临时会话目录」清掉）：

| 位置 | 内容 |
| --- | --- |
| `%TEMP%\chrome-isolator\batches\` | 全新无痕模式每批的临时会话目录 |
| `%TEMP%\chrome-isolator\ctl\` | 子进程输出临时文件 |
| `%LOCALAPPDATA%\ChromeIsolator\persist\session-N` | 保留登录态模式的固定会话目录 |
| `chrome-multi-session\server.log` | 运行日志 |

## 工作原理

Chrome 的每个 `--user-data-dir` 就是一份独立的浏览器数据。本工具给每个窗口分配独立的目录：

- **全新无痕模式**：每次启动时创建独立的批次根目录，把它作为子进程的 `TEMP/TMP` 传给 alterego，使 `ego swarm` 生成的 `session-N` 落在这一批自己的目录里；同时 alterego 会给窗口加 `--incognito`。不同批次、不同窗口之间都不会共享数据。
- **保留登录态模式**：服务直接启动浏览器，窗口 k 使用 `%LOCALAPPDATA%\ChromeIsolator\persist\session-<槽位>`。启动前会检查哪些槽位**还有可见窗口**：
  - 仍有可见窗口的槽位 → **跳过**，新窗口分到下一个空闲槽位（不会挤进别人的会话）；
  - 窗口已关闭（即使 Chrome 进程仍驻留在后台）的槽位 → **复用**（保留原账号登录态）。

### 使用建议

- 想要 3 个互不相通的会话，**一次把窗口数选到 3 再启动**，会得到 `session-0/1/2` 三个独立 profile。
- 窗口开着时再点「启动」，会自动追加到下一个空闲槽位，不会打断已有会话。
- 「全新无痕」每次都是全新身份，不保存任何登录态；需要下次还登着同一个账号，请用「保留登录态」。
- 保留登录态模式下，关闭窗口后会话目录不会自动删除；想彻底清掉账号数据请点「清理临时会话目录」（会一并清掉账号数据，请先关闭窗口）。

## 常见问题

**显示「未找到 Node」**
检查 Node 是否安装且版本 ≥ 20：命令行执行 `node -v`。如果系统里有多个 Node 版本，工具可能选中了旧版；可在命令行确认 PATH 顺序，或把非 shim 目录下的 Node 20+ 放到 PATH 前面。

**显示「未找到 alterego」**
执行上面的 `npm install -g @lvntd/alterego --registry=https://registry.npmjs.org/`。注意不能用 npmmirror 镜像。

**启动后浏览器没出来 / 提示进程创建被拒绝（错误码 5）**
通常是系统进程数接近上限或安全软件拦截，关掉一些窗口再试，或退出工具后重新双击 `start.bat`。

**关闭窗口后仍提示「有启动任务在进行」**
旧版问题，已修复：工具改用时间戳锁（90 秒自动过期）并避免管道阻塞。请更新到最新版本。

**为什么「保留登录态」关掉窗口重开还是原账号？**
这是设计行为：槽位窗口关闭后（包括 Chrome 后台进程还驻留时）会复用原槽位，所以回到原账号；想开新的独立会话请再点「启动」或一次多开几个窗口。

## 许可证

[MIT](LICENSE)

## 致谢

- [@lvntd/alterego](https://www.npmjs.com/package/@lvntd/alterego) — `ego swarm` 窗口编排
