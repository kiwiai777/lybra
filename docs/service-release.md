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
- 检查不过时自动退一次：预演加 `--auto-rollback`。
- 断线后重跑同一条 `apply`：只报告实际结果，不会再切一次。

## 目标主机上留下什么

- `<发布目录>/<服务>-<计划号>/`：这次的新包。上一版的目录原样留着，就是退回依据，不要删。
- `<发布目录>/.lybra-service/<服务>/<计划号>/`：更新前后的参数原值，只有连接账号能读。systemd 服务启动时会读里面的环境文件，在用的不要删。

## 目前不支持

非 Linux 主机、容器里的进程、`Type=forking` 或动态用户的 systemd 服务、包路径不在主进程命令行里的服务。遇到时预演会直接说明，不会动服务。
