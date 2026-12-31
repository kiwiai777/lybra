# 更新运行中的服务

更新一个在跑的服务时，启动参数、环境变量和配置文件默认一项不变。要改的写出来，没写的变化会在停旧进程之前被拦下。

## 声明一次

写一份 JSON（不含任何密码）：

```json
{
  "environment": "test",
  "release_root": "/srv/demo/releases",
  "run": {"manager": "process", "exe": "java", "args": ["--spring.profiles.active=test", "demo-admin"]},
  "package": "demo-admin*.jar",
  "config_files": ["/srv/demo/config/application.yml"],
  "visible": ["--schedule.enabled"],
  "keep_running": [{"id": "gateway", "manager": "systemd", "unit": "demo-gateway.service"}],
  "checks": [{"id": "health", "url": "http://127.0.0.1:8080/health", "contains": "UP"}]
}
```

```
lybra project release-target declare --id demo-admin --host <主机标签> --service demo.json --owner-ref <Owner 确认的出处> --actor <实例> --confirm
```

- `run`：怎么认出这个服务。systemd 写 `{"manager": "systemd", "unit": "…"}`；直接启动的写命令行里更新前后都不变的几段文字。
- `visible`：可以明文显示值的开关。其余参数只说名字，不显示值。
- `start_recipe`（可选）：一条只读命令，打印项目自己启动脚本会用的参数：`{"argv": [...], "env": {...}}`。脚本默认值与运行中的不同，预演就会指出来。
- `release_root` 须已存在，连接账号可写，不能放在验证目录里。
- 当前的包、历史目录都在旧的验证目录里：见下面「历史目录在旧验证目录里」。

全部键见 `schema/config.schema.json` 的 `service_entry_schema`。

## 每次更新

```
lybra release plan   --task-id <卡> --target demo-admin --commit <完整提交> --package <新包>
lybra release apply  --task-id <卡> --target demo-admin --plan-hash <预演给出的哈希>
lybra release verify --task-id <卡> --target demo-admin
lybra release rollback --task-id <卡> --target demo-admin
```

- 改参数：`--set arg:--schedule.enabled=false`、`--set env:MODE=x`、`--unset env:MODE`，并写 `--reason`。值是密码时用 `--set-from env:NAME=<文件>`。
- 新包已在主机的发布目录里：用 `--host-package <路径>`，不再上传。
- 构建时用 `lybra run-long start … --artifact <产物路径>` 登记过制品的，新包必须就是审计核对过的那一份：SHA-256 对不上、或登记晚于审计裁决，预演就停下。没有登记过的照旧，只多一句说明。
- 检查不过时自动退一次：预演加 `--auto-rollback`。
- 断线后重跑同一条 `apply`：只报告实际结果，不会再切一次。

## 在开发卡里直接部署到测试环境

卡面写 `test_deploy: {"target": "demo-admin", "package": "app-*.jar"}`(`package` 可省), 目标须是 `environment` 为 `test` 的服务, 且与代码卡同仓。
执行体用 `lybra run-long start --artifact <包>` 登记构建产物; 审计通过并合入后, `lybra loop` 在结案前执行上面同一套预演与切换。
参数、配置或包有变就停在切换之前, 服务照常运行, 已合入的代码不受影响; 顾问核对后重新 `release plan`, 重跑 loop 会直接执行最新这份计划。
用项目授权的卡, 授权须含目标主机; 用旧式授权的卡, 以声明目标时的 Owner 确认为准。目标上已是这份代码(或包含它的更新代码)时不再部署。生产不走这里。

## 目标主机上留下什么

- `<发布目录>/<服务>-<计划号>/`：这次的新包。上一版的目录原样留着，就是退回依据；更早的按下面的清单回收，不要手工删。
- `<发布目录>/.lybra-service/<服务>/<计划号>/`：更新前后的参数原值，只有连接账号能读。systemd 服务启动时会读里面的环境文件，在用的不要删。

## 发布目录：哪个在用，哪些能回收

服务器上每个发布目录都会标成：正在运行、用于回退、历史版本、没执行过的预演、临时验证、证据、配置、数据、认不出。先看实际进程和启动配置，再看发布记录和卡状态；说不清的一律留下。

声明文件里可以多写三项（都可省）：

```json
{
  "directories": {
    "releases": ["/srv/demo/public"],
    "temporary": ["/srv/demo/try"],
    "config": ["/srv/demo/config"],
    "data": ["/srv/demo/uploads"],
    "evidence": ["/srv/demo/audit"]
  },
  "keep_rollback": 2,
  "kept_packages": [{"host": "builder", "path": "/srv/builds/packages"}]
}
```

- `directories`：`releases` 和 `temporary` 会进清单；配置、数据、证据只保护，从不回收。以前攒下来的公共目录写进 `releases`。
- `keep_rollback`：保留几个回退版本，缺省 1。
- `kept_packages`：写了以后，历史版本的包要在那里找到大小和 SHA-256 都一致的一份才能回收。那台主机连不上、没算完或不一致，包就留下。

第一次接管一台服务器：

```
lybra project validation-root set-host --host <主机标签> --ssh-alias <ssh 别名> --owner-ref <依据> --actor <实例> --confirm
lybra project release-target declare --id <服务> --host <主机标签> --service <声明文件> --owner-ref <依据> --actor <实例> --confirm
lybra project scratch adopt --host <主机标签>
lybra project scratch adopt --host <主机标签> --confirm <预演给出的确认码>
```

接管只读目录、写一份登记，不搬动、不改名、不删除。回退版本认错了，加 `--rollback <目录>` 指明。

之后随时查看和回收：

```
lybra project scratch list  --host <主机标签>
lybra project scratch clean --host <主机标签> --owner-ref <Owner 依据>
lybra project scratch clean --host <主机标签> --owner-ref <Owner 依据> --confirm <预演给出的确认码>
```

- 目录里除了服务包没有别的文件，就整个删；否则只删包，其余原样留下。加 `--inside --path <目录>` 则目录一定留着。
- 执行前逐项重新核对，有变化的只跳过那一项。中途断了，重跑同一条命令接着做。
- 看不到别的用户的进程打开了哪些文件时，清单会说明；用运行服务的账号连接看得最全。
- 认不出的目录：确认用途后用 `lybra project scratch register` 登记到期日，或用 `keep` 长期保留。

## 历史目录在旧验证目录里

以前登记过验证的公共目录，写进 `directories` 会被 `RT_ROOT_FORBIDDEN` 拦下：那里按卡清理，不能同时归发布目录管。用 `--take-over` 把它接管过来。旧登记、运行记录和文件都不改，也**不要先撤销旧登记**，撤销以后、接管以前没有谁护着这批目录。

开始前，把会写这个项目治理仓的机器都升级到支持 `--take-over` 的版本，再重启门服务。旧版本不认识接管标记：它不拦新的验证登记，发布目标撤销后还会照旧按卡清理。

1. 点名留下当前包、回退包、配置和临时目录，直到第 6 步：

   ```
   lybra project scratch keep --host <主机标签> --path <目录> --reason 接管前保留 --actor <实例> --confirm
   ```

2. 声明文件里，`release_root` 用旧目录之外、已经建好的新目录；旧目录写进 `directories.releases`；旧目录里的配置、数据、证据位置写进 `config`、`data`、`evidence`。

3. 预演接管，请 Owner 看过再加 `--confirm`：

   ```
   lybra project release-target declare --id <服务> --host <主机标签> --service <声明文件> --take-over <旧验证目录> --owner-ref <依据> --actor <实例>
   ```

   预演列出每条登记、运行和卡的状态。登记没到期、卡没结束、运行没收口的会拦住并点名：等它结束，或确认已停再照给出的命令收口。登记过期而卡没结束的不拦，目录留到卡结束。

4. 服务运行着的时候登记各目录的用途。先核对正在运行和用于回退的版本，认错了加 `--rollback <目录>`：

   ```
   lybra project scratch adopt --host <主机标签>
   lybra project scratch adopt --host <主机标签> --confirm <预演给出的确认码>
   ```

5. 收口已结束的卡留下的运行：`lybra project validation-root run-finish --batch`，先预演再确认。

6. 解除第 1 步的保留：`lybra project scratch release --host <主机标签> --path <目录> --actor <实例> --confirm`。启动参数指到的目录、运行包和回退包仍留着。

7. 只预演回收清单：`lybra project scratch clean --host <主机标签> --owner-ref <依据>`。Owner 看过清单另行确认，才加确认码执行。

接管以后：

- 平常的清理、结案自动清理、归位、归档后的回收都不碰这个目录，只有上面的发布目录清单能回收它。
- 新的验证登记和运行不能再指向它，改用命令给出的标准目录。已有的运行仍可收口、取证据。
- 撤销发布目标后，它原样保留，不回到按卡清理。目前没有取消接管的命令。
- 服务停着时，按上次记下的启动参数护住它指到的目录；从没记下过，就一个都不回收，等服务运行后再登记一次用途。

## 目前不支持

非 Linux 主机、容器里的进程、`Type=forking` 或动态用户的 systemd 服务、包路径不在主进程命令行里的服务。遇到时预演会直接说明，不会动服务。

systemd 服务不比较资源上限，环境变量不论顺序：资源上限由单元文件决定，更新不会改它。
