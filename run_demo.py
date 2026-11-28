"""固定操作序列演示。

场景 A：普通写与 mmap 写共用底层页，同页不同字节并发修改；
        回写前后的映射失效不能吞掉已确认的普通写。
场景 B：页回写撞上文件截短；另一个 O_DIRECT 读者仍看到旧页。
场景 C：掉电恢复，验证"进程内可见"与"已落盘"之间的界线。

运行：python3 run_demo.py [磁盘目录]
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

from sim import PAGE_SIZE, BusError, Kernel, SimDisk, banner, dump, step

CHECKS: list[tuple[str, bool, str]] = []


def check(label: str, got, want) -> None:
    ok = got == want
    CHECKS.append((label, ok, f"got={got!r} want={want!r}"))
    mark = "✅" if ok else "❌"
    print(f"  {mark} 断言 {label}: {got!r}"
          + ("" if ok else f"  != 期望 {want!r}"))


def check_raises(label: str, fn) -> None:
    try:
        fn()
    except BusError as e:
        CHECKS.append((label, True, str(e)))
        print(f"  ✅ 断言 {label}: 如预期触发 SIGBUS 模型（{e}）")
    else:
        CHECKS.append((label, False, "未触发 BusError"))
        print(f"  ❌ 断言 {label}: 应当触发 SIGBUS 模型却没有")


def scenario_a(k: Kernel, name: str) -> None:
    banner("场景 A：普通写与 mmap 写共用页缓存，同页不同字节并发修改")

    step(1, "建文件，普通写填满第 0 页并 fsync，建立干净基线")
    k.create(name)
    k.pwrite(name, 0, b"A" * PAGE_SIZE)
    k.fsync(name)
    dump(k, name, "基线：缓存与磁盘一致，全 A")

    step(2, "建立共享 mmap，两个入口各改同一页的不同字节")
    m = k.mmap(name, shared=True)
    m[0] = ord("M")          # mmap 改第 0 字节
    m[1] = ord("N")          # mmap 改第 1 字节
    k.pwrite(name, 2, b"WW") # 普通写改第 2、3 字节
    page = k._get_page(k._file(name), 0)
    check("A-同页合并：前 4 字节 = MNWW",
          bytes(page.data[:4]), b"MNWW")
    check("A-页状态为 dirty", page.state, "dirty")
    dump(k, name, "两个入口的修改在同一页内合并，尚未回写")

    step(3, "回写开始（快照固定）→ 回写未完成时普通写再次改页 → 完成回写")
    p = k.writeback_start(name, 0)
    k.pwrite(name, 4, b"ZZ")          # 回写进行中的普通写
    check("A-回写中页状态", p.state, "writeback")
    check("A-快照不含回写期间的新写", p.wb_snapshot[:6], b"MNWW" + b"AA")
    k.writeback_complete(p)
    check("A-完成后因 redirty 仍为 dirty（新写不被快照覆盖）",
          p.state, "dirty")
    check("A-缓存里新写完好", bytes(p.data[:6]), b"MNWWZZ")
    # 磁盘上是快照内容：MNWW + A...，没有 ZZ。
    disk = k.direct_read(name, 0, 6)
    check("A-磁盘停留在快照版本（无 ZZ）", disk, b"MNWW" + b"AA")
    dump(k, name, "回写完成但页被重写：缓存有 ZZ，磁盘还是快照")

    step(4, "模拟映射失效（munmap）后再做已确认的普通写，数据必须保留")
    m.munmap()
    k.pwrite(name, 6, b"KK")
    page = k._get_page(k._file(name), 0)
    check("A-munmap 后缓存页仍在", page.mmap_refs, 0)
    check("A-普通写未被映射失效吞掉", bytes(page.data[:8]), b"MNWWZZKK")
    dump(k, name, "munmap 只摘映射，不回收页、不回滚数据")

    step(5, "fsync 后缓存与磁盘再次一致")
    k.fsync(name)
    check("A-fsync 后磁盘拿到全部已确认写",
          k.direct_read(name, 0, 8), b"MNWWZZKK")
    check("A-页变 clean", page.state, "clean")

    step(6, "drop_caches 回收干净页：进程内副本消失，再读从磁盘缺页重填")
    fid = k._file(name).fid
    k.drop_caches()
    check("A-缓存页已被回收", (fid, 0) in k.pages, False)
    refault = k.pread(name, 0, 8)   # 触发缺页，从块设备重载入
    check("A-缺页重读得到磁盘版本", refault, b"MNWWZZKK")
    check("A-缓存页重新建立", (fid, 0) in k.pages, True)


def scenario_b(k: Kernel, name: str) -> None:
    banner("场景 B：回写撞上 truncate，O_DIRECT 读者仍看到旧页")

    step(1, "两页文件，fsync 建立基线")
    k.create(name)
    k.pwrite(name, 0, b"1" * PAGE_SIZE)
    k.pwrite(name, PAGE_SIZE, b"2" * PAGE_SIZE)
    k.fsync(name)
    dump(k, name, "基线：page[0] 全 1，page[1] 全 2，均已落盘")

    step(2, "缓存读者与 O_DIRECT 读者先读一次旧内容（均为全 1/全 2）")
    check("B-缓存读者 page0", k.pread(name, 0, 4), b"1111")
    check("B-直接IO读者 page0", k.direct_read(name, 0, 4), b"1111")

    step(3, "普通写把 page[0] 改成全 X（只在缓存，尚未回写）")
    k.pwrite(name, 0, b"X" * PAGE_SIZE)
    check("B-缓存读者立刻看到新页 X", k.pread(name, 0, 4), b"XXXX")
    check("B-O_DIRECT 读者绕过缓存，仍看到磁盘旧页 1",
          k.direct_read(name, 0, 4), b"1111")
    dump(k, name, "同一时刻两个读者两种视图：新页在 RAM，旧页在磁盘")

    step(4, "page[0] 开始回写（IO 在途），普通写在途改页，truncate 随后进场")
    m = k.mmap(name, shared=True)   # 映射钉住两页
    inflight = k.writeback_start(name, 0)
    k.pwrite(name, 0, b"Y" * 4)     # 回写在途的普通写：快照已固定，
                                    # 这 4 个字节只进缓存、不进本次块 IO
    check("B-在途普通写使页 redirty", inflight.redirtied, True)
    check("B-在途普通写进程内立即可见", k.pread(name, 0, 4), b"YYYY")
    check("B-本次块 IO 的快照仍是旧值 X",
          inflight.wb_snapshot[:4], b"XXXX")
    print("    → 此时截断线程进场：")
    k.truncate(name, PAGE_SIZE // 2)  # 内部必须先等回写完成
    check("B-回写 IO 已结束（被 truncate 等待）",
          inflight.state in ("clean", "dirty"), True)
    check("B-在途写 Y 经历 redirty 后被 truncate 的尾部回写落盘，页归 clean",
          inflight.state, "clean")
    check("B-截断后在途普通写仍在缓存前 4 字节",
          k.pread(name, 0, 4), b"YYYY")
    check("B-page[1] 被映射钉住且标记失效",
          k.pages[(k._file(name).fid, 1)].invalid, True)
    check("B-内存 EOF 已截到 32", k._file(name).size, PAGE_SIZE // 2)
    dump(k, name, "截断后：page[0] 在途写保留待再次回写；page[1] 失效待 "
                  "SIGBUS；磁盘 inode 大小未变")

    step(5, "各读路径的表现")
    check("B-缓存读 EOF 内数据（在途写 Y 已合并进页）",
          k.pread(name, 0, 4), b"YYYY")
    check("B-缓存读到新 EOF 为止，尾部被钳掉",
          k.pread(name, 0, PAGE_SIZE),
          b"Y" * 4 + b"X" * 28)
    check("B-越过 EOF 的缓存读被钳为空",
          k.pread(name, PAGE_SIZE, 4), b"")
    check_raises("B-mmap 访问失效页 -> SIGBUS",
                 lambda: m[PAGE_SIZE])
    check_raises("B-mmap 访问 EOF 与页尾之间 -> SIGBUS",
                 lambda: m[40])
    # 磁盘旧块仍在（元数据还没落盘，page[1] 块设备内容也没被清零）。
    # 块映射已从内存 inode 摘除，只能从原始块设备按内容找残留。
    stale_blocks = [phys for phys, blob in k.disk.blocks.items()
                    if blob == b"2" * PAGE_SIZE]
    check("B-原始块设备上 page[1] 旧页残留全 2（已无映射指向，成了孤儿块）",
          len(stale_blocks) == 1, True)
    check("B-O_DIRECT 按内存 EOF 只能读前 32 字节",
          k.direct_read(name, 0, PAGE_SIZE), b"Y" * 4 + b"X" * 28)
    # 只回写数据页，不 fsync：Y 耐久到块设备，但 inode EOF=32 仍是易失的。
    k.writeback_all(name, who="显式回写")
    check("B-数据回写后在途普通写 Y 已在磁盘",
          k.direct_read(name, 0, 4), b"YYYY")
    check("B-但磁盘 inode EOF 仍是旧值 128（未 fsync 元数据）",
          k.disk.lookup(name)["size"], 2 * PAGE_SIZE)
    m.munmap()
    dump(k, name, "失效页随 munmap 回收；旧页只剩块设备上的残留")

    step(6, "对照文件 gamma：同样截断，但截断后立刻 fsync（耐久点推进）")
    k.create("gamma")
    k.pwrite("gamma", 0, b"g" * PAGE_SIZE)
    k.pwrite("gamma", PAGE_SIZE, b"h" * PAGE_SIZE)
    k.fsync("gamma")
    k.truncate("gamma", PAGE_SIZE // 2)
    k.fsync("gamma")
    check("B-gamma 磁盘 inode EOF 已推进到 32",
          k.disk.lookup("gamma")["size"], PAGE_SIZE // 2)


def scenario_c(k: Kernel, disk_dir: str, name_a: str, name_b: str) -> None:
    banner("场景 C：掉电恢复——划清进程内可见与已落盘的界线")

    step(1, "制造三种状态：已 fsync / 只回写未 fsync / 只在缓存的脏写")
    k.create("victim")
    k.pwrite("victim", 0, b"D" * PAGE_SIZE)
    k.fsync("victim")                       # 耐久基线
    k.pwrite("victim", 0, b"E" * 8)         # 脏写，仅在 page cache
    k.pwrite("victim", PAGE_SIZE, b"F" * PAGE_SIZE)  # 新页，仅缓存
    check("C-掉电前进程内可见",
          k.pread("victim", 0, 8), b"E" * 8)

    # 场景 B 的文件：truncate 后从未 fsync，元数据改动是易失的。
    size_b_mem = k._file(name_b).size
    size_b_disk = k.disk.lookup(name_b)["size"]
    print(f"  · {name_b}: 内存 EOF={size_b_mem}，"
          f"磁盘 inode EOF={size_b_disk}（truncate 未 fsync）")
    step(2, "掉电：丢弃整个内核（page cache 属易失 RAM），块设备保留")
    k.disk.power_off()
    del k
    print("  ⚡ 内核与 page cache 全部消失，只剩 blocks.bin + 旧 meta.json")

    step(3, "新进程从磁盘镜像恢复（独立子进程，模拟重启后的内核）")
    repo = os.path.dirname(os.path.abspath(__file__))
    proc = subprocess.run(
        [sys.executable, "-I", os.path.join(repo, "recover.py"), disk_dir],
        capture_output=True, text=True, check=True)
    print(proc.stdout)
    if proc.stderr:
        print("STDERR:", proc.stderr)

    step(4, "在本进程也重新挂一块磁盘，直接核对耐久内容")
    disk2 = SimDisk(disk_dir)
    disk2.load_blocks(PAGE_SIZE)
    v = disk2.lookup("victim")
    phys0 = int(v["block_map"]["0"])
    recovered = disk2.block_read(phys0, PAGE_SIZE)[:8]
    check("C-恢复后只剩上次 fsync 的内容（脏写 E 丢失）",
          recovered, b"D" * 8)
    check("C-未回写的新页 F 在块设备上不存在",
          "1" in v["block_map"], False)
    b_meta = disk2.lookup(name_b)
    check("C-truncate 未 fsync：恢复后 inode EOF 回到旧值 128",
          b_meta["size"], 2 * PAGE_SIZE)
    stale = disk2.block_read(int(b_meta["block_map"]["1"]), PAGE_SIZE)
    check("C-旧块映射随旧 inode 恢复，page[1] 的全 2 重新可见"
          "（截断被掉电撤销）",
          stale, b"2" * PAGE_SIZE)
    g_meta = disk2.lookup("gamma")
    check("C-对照：截断后 fsync 过的 gamma 保持新 EOF=32",
          g_meta["size"], PAGE_SIZE // 2)
    check("C-gamma 的块映射已摘掉 page[1]（截断耐久）",
          "1" in g_meta["block_map"], False)
    check("C-场景 A 的 fsync 内容耐久",
          disk2.block_read(int(disk2.lookup(name_a)["block_map"]["0"]),
                           PAGE_SIZE)[:8],
          b"MNWWZZKK")


def main() -> int:
    disk_dir = sys.argv[1] if len(sys.argv) > 1 else "/tmp/simdisk-demo"
    if os.path.exists(disk_dir):
        shutil.rmtree(disk_dir)
    disk = SimDisk(disk_dir)
    k = Kernel(disk)

    scenario_a(k, "alpha")
    scenario_b(k, "beta")
    scenario_c(k, disk_dir, "alpha", "beta")

    banner("汇总")
    failed = [c for c in CHECKS if not c[1]]
    for label, ok, detail in CHECKS:
        print(f"  {'✅' if ok else '❌'} {label}"
              + ("" if ok else f"  [{detail}]"))
    print(f"\n共 {len(CHECKS)} 项断言，失败 {len(failed)} 项。")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
