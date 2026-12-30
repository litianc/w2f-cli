# P1 真机验收与 SMART 对照手册

第六项为**待授权、未执行**。影子、设备 A/B、恢复采集、切流分别确认范围。下文只给出已有合规环境的操作步骤，不安装、不提权、不启用投递。只在受控本地终端操作，关闭 shell 跟踪。路径、原始诊断、配置、进程命令行、群标识和 SMART 原始 JSON 不离机。任何一项缺证据均保持待验收。

## 可随时复验的合成门禁

在仓库根目录用已有 QA Python 环境（含 sqlcipher3、psutil），在同卷 APFS 私有临时目录运行。Linux、Windows 缺少 Darwin 接口，脚本给出 skipped 并非零退出。CI 在 macOS 实跑 quick、合成影子和 doctor，其他平台继续运行可移植单测。

```sh
umask 077
python -m client doctor --check-io
python scripts/shadow_compare.py
python scripts/verify_p1_gates.py --mode quick
python scripts/verify_p1_gates.py --mode full
```

- quick 默认 300 次，full 默认 100000 次。`--rounds N` 只改并发次数，缩短后不可按十万次签字。也可单跑 `python scripts/stress_snapshot_io.py --mode full`。成功并发快照数不含空 WAL 预检与停写排空，尝试次数包含这两次及围栏重试。独立队列用 WAL 和 FULL，每批消息与游标同事务，不设去重约束。每次读核对提交标记、最大 ID 与新增有序行，最终逐行对账。写入目标 200 条/秒，实测低于 190 视为负载不足，15 秒无快照进展触发看门狗。
- 每个变异先跑原版，再在独立子进程对临时模块副本做单点替换。只有对应断言失败才计入 7/7。轮转要先读到缺钥错误再补钥续页。零回写比较 4 MiB 未 checkpoint 负载的克隆主文件 SHA-256，检查打开前、查询时与关闭后的克隆 shm，拦截 Python 文件打开和元数据查询对源 shm 的访问。该探针不提供内核级调用追踪。
- 噪声测试共享 balanced 状态机，真实 kqueue，20 条/秒写入同分片另一表。quick 观察约 30 秒，目标每 12 秒，full 观察约 180 秒，目标每 60 秒。快照率含通知后的取页，不含订阅建基线。漏采、额外唤醒均须为零，快照率 ≤1 次/秒，P95 ≤4 秒，目标 ≤3.5 秒。小样本 P95 是最大值。`synthetic_ok` 只覆盖前五项。

## 独立的 72 小时只读影子

先核对已有 daemon 的版本、私有 0700 运行目录、0600 socket、授权账号和 CLI 的绝对配置路径。只使用已核验直连 P0 扩展的 `rion-wechat-cli`，须接受 `RION_WECHAT_READER_CONFIG`，独立于用户 HOME 和默认 PATH，配置内使用绝对路径。禁止使用转发到 UDS 的包装器。确认所有目标有权限、源库世代一致，从已核准的完整水位起步，不能用跨页最大 ID。CLI 会把目标作为参数传递，只在本地受控环境使用。

在仓库外由当前用户建立 0700 私有目录与 0600 清单，替换所有占位符。`cursors` 可放 1 到 10 个稳定目标与各自水位，示例数字仅表示字段类型。该文件不含密钥。

```json
{
  "cli": "/ABS/bin/rion-wechat-cli",
  "runtime": "/ABS/runtime",
  "reader_config": "/ABS/config.json",
  "cursors": {"TARGET_A": 123, "TARGET_B": 456}
}
```

```sh
umask 077
PRIVATE=/ABS/private-run
python scripts/shadow_compare.py --live --config "$PRIVATE/manifest.json" > "$PRIVATE/shadow.jsonl"
```

另开本机终端，用 `tail -n 1 /ABS/private-run/shadow.jsonl` 每分钟检查一次。每轮遍历所有目标，完成后等 1 秒。首请求并发获取上界，任何不一致（包括同时到达的消息）立刻停查，复核后重新计时。后续页固定上界与初始下界，按时间和 ID 联合推进。影子只比较，不写业务游标、生产队列，不上传或投递。旧端运行在临时 HOME，禁用 daemon 路由，新端直接调用 UDS，逐连接通过 LOCAL_PEERPID 固定进程并查存活。只保留脱敏 JSONL。真实比对会额外启动 CLI，**不可与 SMART 的 B 窗口重叠**。

- 终态要求 `complete`、退出 0、≥259200 秒、所有目标有样本、差异 0、`comparison_ok=true`。中断、无样本、断连、进程更换、降级、缺钥及快照异常均停止。定期报告的 running 不作结论。
- 记录 readerd 当前 RSS 与采样峰值，≤200000000 字节。每个完整小时至少两次采样，最近六个完整小时中位数严格递增即停止，未满六小时为 null。短跑不能证明无泄漏。快照数、噪声过滤率取该进程 stats.io 相对启动采样的增量，过滤率分母是 watch_scans，零分母为 null。独占 daemon 才能归因。
- P50 ≤1.5 秒、P95 ≤3.5 秒，最近秩法。合成模式从源事务提交返回到独立 SQLite 队列提交返回计时。实机影子只能估算 create_time 到两端读完的间隔，含取整、积压和 CLI 开销，缺有效时钟为 unavailable。`measured_latency_ok=null` 表示缺实测，不能凭估算签字。切流还需经授权的可靠入队延迟证据。若估算超标先止损调查。
- 发现差异、超标、服务或用户体验异常立即 Ctrl-C 停止前台影子，核对退出和清理结果。不要删除源文件、做 checkpoint、重建队列或跳过异常页。没有开始采集时无需启动任何进程。

## SMART A/B 与进程口径

在同一机器、物理 NVMe 设备、系统与微信版本、供电及唤醒策略下分窗。用 `diskutil apfs list` 在本地核对数据卷的物理存储，再用 `diskutil list physical` 确认整盘编号。若跨设备、RAID、虚拟化或桥接导致统计范围不明，标记不可用。不得用 APFS 合成卷号代替物理盘。

1. A 仅运行微信，停止本次验收涉及的所有 w2f 进程，持续至少 24 小时。B 运行微信和已批准的 P1 daemon、10 群采集端，先观察 24 小时，延长到 72 小时，在 0、24、72 小时分别采样。正式 72 小时裁决还应补足匹配的 72 小时 A 对照。按相同工作日与时段配对，有条件时交换先后复测。
2. 预先确定十群范围和媒体策略，B 使用独立、已配置、容量足够的验收状态，禁用上传和投递。手动核对运行进程和 stats.io 快照增量，确认未回退，出现积压满、重启或失去观测即判窗口无效。记录消息数、媒体量、睡眠、系统升级、备份、Spotlight、构建及其他后台 I/O。窗口内不做压测、影子、手动补采或磁盘清理。
3. 在各窗口边界各调用一次以下函数，只记录时间和整数。使用已有且已获准运行的 smartctl。失败、无权限、无字段、计数回绕、重置或可信度不足时记 N/A，保留空缺，不以零代替。

```sh
DEVICE=/dev/diskN
sample_duw() {
  python - "$DEVICE" <<'PY'
import json, subprocess, sys, time
try:
    p = subprocess.run(["smartctl", "-j", "-A", sys.argv[1]], capture_output=True,
                       timeout=20, check=True)
    n = json.loads(p.stdout)["nvme_smart_health_information_log"]["data_units_written"]
    if type(n) is not int or n <= 0:
        raise ValueError
    print(int(time.time()), n)
except Exception:
    sys.exit("SMART unavailable")
PY
}
sample_duw
```

[smartctl 的 NVMe 属性读取](https://man.archlinux.org/man/smartctl.8.en)及[输出字段实现](https://github.com/mirror/smartmontools/blob/master/nvmeprint.cpp)对应 [NVMe SMART 计数定义](https://learn.microsoft.com/en-us/windows/win32/api/nvme/ns-nvme-nvme_health_info_log)。Data Units Written 为控制器统计的主机写入量，单位为 1000 × 512 字节，计数向上取整，短窗口有量化误差。每窗口 `MB/天 = (结束 DUW − 开始 DUW) × 512000 × 86400 / 实际秒数 / 1000000`。以 B 的日值减 A 的日值，保留带符号结果和各自原始四元组。负差、漂移大或明显受背景影响时重测。

```sh
python - A_START_SEC A_START_DUW A_END_SEC A_END_DUW B_START_SEC B_START_DUW B_END_SEC B_END_DUW <<'PY'
import sys
def daily(t0, n0, t1, n1):
    if not (t1 > t0 and n1 >= n0 > 0):
        sys.exit("invalid window")
    return (n1 - n0) * 512000 * 86400 / (t1 - t0) / 1e6
v = list(map(int, sys.argv[1:]))
a, b = daily(*v[:4]), daily(*v[4:])
print(dict(A_MB_day=a, B_MB_day=b, delta_MB_day=b-a))
PY
```

同时采集应用层进程计数。以下命令只读已核准 PID，按 readerd、采集端分别取首尾差和按日值。重启、PID 复用或进程退出漏记时标记不完整。`stats.io.today_write_bytes` 在午夜或重启重置，不能直接跨日相减。

```sh
python - READERD_PID COLLECTOR_PID <<'PY'
import ctypes, sys, time
for arg in sys.argv[1:]:
    pid = int(arg)
    info = (ctypes.c_uint64 * 20)()
    if pid <= 0 or ctypes.CDLL(None).proc_pid_rusage(pid, 2, ctypes.byref(info)):
        sys.exit("rusage unavailable")
    print(int(time.time()), info[10], info[-2], info[-1])
PY
```

Darwin `rusage_info_v2` 的进程启动标记、累计磁盘读和写字节用于核对同一进程的增量。静默应用写入目标 <0.5 MB/天，活跃读量参考 20～50 GB/天。APFS 元数据、间接 CoW 及其他进程并非都归入本进程计数。设备侧主机写入增量预算上限为 400 MB/天。真实 NAND 编程量还受设备内部写放大影响，需要独立厂商遥测，DUW 无法提供该值。**仅当真机 72 小时 SMART A/B 排除干扰后差分仍超过 400 MB/天，才立项 P2 只读 SQLite VFS**。合成跑、24 小时初筛、进程计数或缺失值均不能触发立项。

## 前台验收与一键退回 P0

下列操作只供另获采集授权后的本地验收。先确认状态目录已绑定正确的直连 rion CLI 和十个目标，旧进程已退出、无 LaunchAgent 自动拉起，保留原队列和游标。前台命令会写入指定的验收队列。终端输出仅留本机。

```sh
STATE=/ABS/acceptance-state
export RION_WECHAT_READER_CONFIG=/ABS/config.json
export W2F_READERD_RUNTIME=/ABS/runtime
rollback_p0() {
  W2F_READERD_DISABLE=1 python -m client --state-dir "$STATE" mac run --local-only --interval 10
}
W2F_READERD_DISABLE=0 python -m client --state-dir "$STATE" mac run --local-only --profile-mode balanced
```

止损时 Ctrl-C 退出前台 P1，确认锁已释放，再运行 `rollback_p0`。`W2F_READERD_DISABLE=1` 在 native() 入口优先于指定 runtime、默认 socket 和读取器名称，覆盖分页、媒体、订阅和健康探测。单独 unset runtime 仍可能命中默认 socket。核实原游标续读、队列无重复、专用 daemon 的快照不再因本进程增长。该变量仅对继承它的新进程有效，已安装的 LaunchAgent 不会读取当前 shell 的变化，必须继续停用，直至另行获准更新其环境并复核。复核异常先停止采集并保留证据，不自动重试切流。
