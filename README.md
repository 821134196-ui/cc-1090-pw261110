# 页缓存教学模型：普通写 × mmap 写 × 回写 × truncate × 掉电

一个纯 Python 的**本地 page cache 模型**，用固定操作序列演示下面几件事：

1. 普通 buffered write 与共享 mmap 的存储操作**共用同一份缓存页**，两个入口
   同时改同一页的不同字节时，修改在页内合并；
2. 回写开始即对页内容**拍快照**，回写进行中页被再次改写会 redirty，回写完成
   不会用旧快照覆盖新写；映射失效（munmap / truncate）同样不能吞掉已确认的写；
3. 页回写撞上文件截短（truncate）时的串行化，以及另一个绕过缓存的读者
   （O_DIRECT）仍看到磁盘上的旧页；
4. **进程内可见**（page cache，易失 RAM）与**已写到模拟磁盘**（块设备 +
   持久 inode）两条内容界线，并用掉电恢复验证界线在哪里。

## 运行

```bash
python3 run_demo.py                 # 默认磁盘镜像目录 /tmp/simdisk-demo
python3 run_demo.py .simdisk/demo   # 自定义目录（每次运行自动清空重建）
```

恢复步骤由独立子进程 `python3 -I recover.py <目录>` 执行，`-I` 隔离模式保证
它不继承主进程任何内存状态——重启后的内核只能从磁盘镜像缺页读入。

共 44 项断言，全部通过才算演示成功。

## 模型结构

| 组件 | 文件 | 对应真实系统 |
|---|---|---|
| `SimDisk` | `sim/simdisk.py` | 块设备（`blocks.bin`）+ 磁盘 inode（`meta.json`） |
| `Kernel` / `Page` / `MMap` | `sim/kernel.py` | VFS、page cache、共享映射、flush 线程、truncate 串行化 |
| 状态观察 | `sim/view.py` | 并排打印 cache 视图与磁盘块视图 |
| 固定序列 | `run_demo.py` | 三个场景的确定性操作脚本 |
| 重启恢复 | `recover.py` | 掉电后从零挂载的新内核 |

教学模型把页大小设为 64 字节（真实机器通常 4096），所有机制与页大小无关。

## 两条内容界线（本模型的核心）

```
进程 / 内核视角（易失，掉电即失）              磁盘视角（耐久）
┌─────────────────────────────┐         ┌──────────────────────────────┐
│ 内存 inode: size / block_map│         │ 磁盘 inode: 仅 fsync 时推进   │
│ page cache: clean/dirty/    │  块IO   │ blocks.bin: block_write 完成  │
│             writeback 页    │ ──────▶ │             即耐久（含旧孤儿块）│
└─────────────────────────────┘         └──────────────────────────────┘
        buffered read / mmap 只看左边          O_DIRECT 绕过左边直接看右边
```

- `block_write()` 是同步块 IO，返回即落盘；但块映射 / EOF 等 inode 元数据
  只在 `fsync()` 时才从内存 inode 推进磁盘 inode。
- 因此 truncate 之后、fsync 之前掉电：块设备上的新内容还在，但 EOF 和块映射
  回到旧 inode——场景 C 里 beta 文件的截断被掉电"撤销"，而 fsync 过的
  对照文件 gamma 保持截断后状态。

## 三个固定场景

### 场景 A：两个写入口共用页 + 映射失效不丢已确认写

- mmap 改 page[0] 第 0–1 字节、普通 pwrite 改第 2–3 字节 → 同一页内合并；
- 回写开始后（快照固定）普通写再改第 4–5 字节 → 完成回写后页保持 dirty，
  磁盘停留在快照版本，缓存保留新写；
- munmap 后普通写第 6–7 字节 → 映射解除不回收页、不回滚数据；
- drop_caches 回收干净页后，再读触发缺页、从磁盘重填。

### 场景 B：回写撞 truncate + 读者看到旧页

- page[0] 改成新内容但未回写时：buffered 读者看到新页，O_DIRECT 读者
  仍读到磁盘旧页（同一时刻两种视图）；
- 回写 IO 在途时普通写改页（redirty），truncate 进场后**先等块 IO 结束**
  再摘页；在途写被随后的尾部回写带上磁盘，没有被旧快照覆盖；
- 落在新 EOF 之外且被 mmap 钉住的页标记失效，再访问 → SIGBUS 模型；
- 被摘除映射的旧块成为块设备上的孤儿块，正常读路径不可见；
- 对照文件 gamma 截断后 fsync，与 beta（只回写数据、不 fsync 元数据）
  在场景 C 形成耐久对照。

### 场景 C：掉电恢复

掉电直接丢弃整个 `Kernel`（page cache 是 RAM），只留磁盘镜像。恢复后验证：

| 掉电前的状态 | 恢复结果 |
|---|---|
| victim 的脏写 E（仅在缓存，未回写） | 丢失，回到上次 fsync 的 D |
| victim 的新页 F（缓存页都没建块映射） | 块设备上不存在 |
| beta 的 truncate（未 fsync 元数据） | EOF 回到 128，旧页全 2 重新可见 |
| gamma 的 truncate（fsync 过） | 保持 EOF=32，page[1] 映射已摘除 |
| alpha 已 fsync 的全部已确认写 | 完整保留（MNWWZZKK） |

## 与真实 Linux 的对应与简化

- 回写拆成 `writeback_start` / `writeback_complete` 两个显式调用，用来把
  "IO 在途时另一路写进场"的交错序列钉死；真实内核由 flush 线程与
  PageWriteback 位异步完成同样的状态机。
- truncate 等待在途回写对应 `inode_dio_wait()` / `truncate_inode_page()`
  对页锁与回写位的串行化；映射钉住的失效页访问触发 SIGBUS 与
  `mm/memory.c` 的行为一致。
- 简化之处：单线程确定性调度（无真实竞态）、块 IO 永远成功、无日志文件系统
  的崩溃恢复顺序、无 PTE 层（mmap 直接操作 `Page.data`）。
