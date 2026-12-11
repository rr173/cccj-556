# AAF 工程原地整理（compaction）与多版本会话

为 **pyaaf2 写出的 4 KiB 扇区 AAF（CFB 复合文档）** 提供磁盘空间回收、
崩溃安全的名称更正，以及多版本只读会话。

## 解决的问题

pyaaf2 删除对象时只在 FAT 里把扇区标记为 `FREESECT`，只有文件**尾部**
的空闲扇区会在关闭时被截断。删除位于文件中段的大录音后，这些扇区仍占用
磁盘。本模块在保持原路径为普通文件、且其它进程仍可打开旧会话读取的前提
下，把存活扇区重新排布并把释放的空间真正归还给文件系统。

## 公共接口

```python
from compact import open_project

project = open_project("/path/to/project.aaf")

# 只读快照会话：名称与字节布局在会话生命周期内固定
session = project.open_session()
session.name(mob_id)                 # 打开时的名称
session.read_essence(mob_id, offset, length)   # 任意样本位置精确读取
session.read_all_essence(mob_id)

# 崩溃安全的名称更正（先落 journal，再烘焙进镜像）
project.rename(mob_id, "new name")

# 回收已删除对象占用的磁盘空间
project.compact()

project.close()
```

## 关键性质

- **原路径仍是普通文件**：整理后 `aaf2.open(path)` 可直接打开，不是符号链接。
- **对象保真**：存活对象的 MobID、属性、引用、内嵌素材字节逐字节保留；
  被删除对象不会重新出现（其孤立 CFB 目录项被清除并重建红黑树）。
- **多版本快照**：会话持有打开时那一代镜像的文件描述符。整理产生新一代
  镜像（影子分页），旧 inode 由会话保活；旧会话通过迁移表沿代际路由扇区，
  始终读到打开时的名称和字节。新会话读到最新名称。
- **可在会话打开时整理与改名**：读不阻塞；写操作（rename/compact）串行。
- **崩溃安全（两阶段提交）**：
  - 写入中途被强杀 → 工程仍可读，可再次整理（已确认的改名保留，未确认的
    可保留或撤回）；
  - 提交标记落盘后被强杀 → 重开时完成安装，已归还的空间保持归还。
- **磁盘峰值有界**：先打洞已删除的 FREESECT/孤立扇区，再按 4 MiB 段把存活
  数据写入影子并 fsync，随后打洞等量源扇区。额外峰值与工程大小无关，
  实测 640 MiB 工程额外峰值约 0.01 MiB（预算 48 MiB）。

## 范围限制

仅支持 pyaaf2 写出的 **4096 字节扇区、64 字节 mini 扇区、v4** AAF。
512 字节扇区或非 CFB 文件在 `open_project` 时显式拒绝。依赖 Linux
`fallocate(PUNCH_HOLE)` 释放中段块（保留文件大小，读已释放区返回零，而这些
区不属于任何存活对象）。

## 模块

- `cfb_compact.py`：纯 CFB 层确定性压缩计划（扇区重映射、mini stream 重打包、
  目录树重建、FAT/DIFAT 再生、Name 属性重写）。
- `aaf_meta.py`：基于文件描述符的最小只读 AAF 元数据解析（供快照会话使用，
  因为旧 inode 可能已从目录解除链接）。
- `aaf_project.py`：编排层（journal、影子分页、打洞平衡、代际迁移路由、
  会话、锁与崩溃恢复）。

## 测试（`../compact_tests`）

- `test_small.py`：端到端正确性、两次改名、两次整理、跨代读取。
- `test_integrity.py`：MobID/属性/引用保真、字节一致、红黑树校验。
- `test_crash.py`：子进程强杀三类崩溃点的恢复。
- `test_concurrent.py`：改名与整理并发、长生命周期会话。
- `test_representative.py`：640 MiB 代表性工程，断言回收 ≥224 MiB、
  额外峰值 <48 MiB、并发精确读取。
- `repro_race.py`：多次整理 + 并发读的竞态回归。
