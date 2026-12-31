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
- `release_root` 须已存在，连接账号可写，不要放在验证目录里。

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
授权仍须含目标主机。目标上已是这份代码(或包含它的更新代码)时不再部署。生产不走这里。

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

## 目前不支持

非 Linux 主机、容器里的进程、`Type=forking` 或动态用户的 systemd 服务、包路径不在主进程命令行里的服务。遇到时预演会直接说明，不会动服务。

systemd 服务不比较资源上限，环境变量不论顺序：资源上限由单元文件决定，更新不会改它。
