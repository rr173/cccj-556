# reviewspace — 可重开的 AAF 审片工作区

针对本地 AAF 中**指定合成的一条声音轨**的 Python 审片工作区。
原 AAF 作为第 0 版保持原样；编辑、意见、审片单、归并全部持久化在工作区
目录里，跨进程关闭和重开都能继续使用。

## 模型

* 目标轨与源轨统一为每秒 48,000 个采样位置，原点为零；区间含起点不含终点。
* 轨道内容由 **piece**（一段被引入的不可变内容）组成：初始载入时每个组分
  一个 piece，每次编辑插入的空白/源录音都是新 piece。意见登记的是圈选时
  覆盖的 piece 区间，因此：
  * 插入的新片段不属于任何既有意见，哪怕用的是同一底带的同一段录音；
  * 删除意见覆盖的一部分时，剩下的部分跟随各自原有的内容，可分成多段；
  * 全部删掉时意见仍可查，`removed` 标为真；
  * 片段切分或相邻合并不改变定位结果。

## 用法

```python
from reviewspace import ReviewWorkspace, Filler, SourceRef

# 建立工作区：原 AAF 复制为第 0 版，永不修改
ws = ReviewWorkspace.create('wsdir', 'original.aaf',
                            composition='REVIEW_COMP', slot_id=2)

# 编辑：替换 / 插入 / 删除；每次确认产生递增修订号；越界抛 EditError
ws.replace(48000, 96000, SourceRef(mob_id, track=1, start=48000, length=24000))
ws.insert(0, Filler(12000))
ws.delete(108000, 156000)

# 查阅：仍可查修订的轨道片段及源位置
ws.segments(rev=1)          # [TrackSegment(kind, start, length, source), ...]
ws.save_aaf('cut.aaf')      # 当前稿另存为普通 AAF，其他对象与媒体字节保留

# 审片：凭修订号圈段登记意见；查看当前稿时显示原修订、原区间、现位置
cid = ws.add_comment(rev=1, start=2000, end=5000, text='此处爆音')
for c in ws.comments():
    print(c.rev, (c.start, c.end), c.positions, c.removed, c.text)

# 外地审片：领取固定版本审片单，断网后凭单补交，主动归还前有效
sid = ws.checkout()                 # 钉住当前修订
ws.sheet_comment(sid, 2000, 5000, '补交的意见')   # 与领单时就交一致
ws.return_sheet(sid)

# 归并：截至某修订的历史被归并；当前稿与有效审片单钉住的稿件仍可查
ws.squash(4)

# 重开：已确认的编辑/意见/审片单都保留，未确认的操作完整撤回
ws = ReviewWorkspace.open('wsdir')
```

## 崩溃安全

每次确认的操作是 `journal.log` 里一条 `[长度][CRC32][JSON]` 记录，
写入并 fsync 后才算确认。进程在写记录途中被强杀时，重开会在第一个坏帧
处截断日志：未确认的操作完整撤回，已确认的全部保留，当前稿与意见定位
互相对应。另存 AAF 先写临时文件再原子改名，原 AAF 不受影响。

## 多进程

变更操作在文件锁内先重放日志再追加，多进程可同时使用同一工作区；
只读接口使用内存状态，用 `ws.refresh()` 同步其他进程的变更。

## 测试

```
python3 tests_review/test_reviewspace.py
```
