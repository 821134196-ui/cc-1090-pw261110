"""掉电后的恢复进程：只信任磁盘镜像，从零重建一个内核。

由 run_demo.py 以 `python3 -I recover.py <磁盘目录>` 启动，
独立进程模拟"重启后的机器"：没有任何旧 page cache 可用，
第一次读必须从块设备缺页载入。
"""

from __future__ import annotations

import os
import sys

# -I 隔离模式下脚本目录不会自动进 sys.path，显式补上仓库根目录。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sim import PAGE_SIZE, Kernel, SimDisk  # noqa: E402


def main() -> int:
    disk_dir = sys.argv[1]
    disk = SimDisk(disk_dir)
    disk.load_blocks(PAGE_SIZE)
    k = Kernel(disk)

    print("  ┌─ 恢复进程：按磁盘上持久化的元数据挂载")
    for name, meta in sorted(disk.meta["files"].items()):
        # 在内核里按磁盘 inode 重建文件对象（不经过 page cache）。
        k.create(name)
        f = k.files[name]
        f.size = meta["size"]
        for logical, phys in meta["block_map"].items():
            f.block_map[int(logical)] = phys
            k._next_phys = max(k._next_phys, phys + 1)
        print(f"  │ 挂载 {name}: 持久化 EOF={meta['size']}, "
              f"块映射={dict(sorted((int(lo), ph) for lo, ph in meta['block_map'].items()))}")

    print("  │")
    for name in sorted(k.files):
        f = k.files[name]
        print(f"  │ {name}: 重启后第一次读（缺页，从块设备载入）")
        for index in range((f.size + PAGE_SIZE - 1) // PAGE_SIZE):
            phys = f.block_map.get(index)
            data = disk.block_read(phys, PAGE_SIZE)
            head = bytes(data[:8])
            print(f"  │   page[{index}] phys={phys} 前8字节={head!r}")
    print("  └─ 恢复完成：以上即掉电后真实可访问的全部数据")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
