"""把"进程内可见"（page cache）与"已写到磁盘"（块设备 + 元数据）
并排打印出来，让两条界线始终肉眼可辨。"""

from __future__ import annotations

from .kernel import PAGE_SIZE, Kernel


def _show(data: bytes, size: int) -> str:
    chars = []
    for i, b in enumerate(data):
        if i >= size:
            chars.append("·")          # EOF 之外
        elif b == 0:
            chars.append("␀")
        elif 32 <= b < 127:
            chars.append(chr(b))
        else:
            chars.append("?")
    return "".join(chars)


def dump(kernel: Kernel, name: str, title: str) -> None:
    f = kernel.files[name]
    npages = max(1, (f.size + PAGE_SIZE - 1) // PAGE_SIZE)
    # 被截断但仍被映射钉住的失效页也要展示。
    extra = sorted(p.index for p in kernel.pages.values()
                   if p.fid == f.fid and p.index >= npages)
    all_indexes = list(range(npages)) + extra

    on_disk = kernel.disk.lookup(name)
    disk_eof = on_disk["size"] if on_disk else "（inode 尚未落盘）"
    print()
    print(f"  ┌─ 状态观察：{title}")
    print(f"  │ 内存 EOF = {f.size}    磁盘 inode EOF（上次 fsync）= {disk_eof}")
    for index in all_indexes:
        page = kernel.pages.get((f.fid, index))
        phys = f.block_map.get(index)
        disk = (kernel.disk.block_read(phys, PAGE_SIZE)
                if phys is not None else b"\x00" * PAGE_SIZE)
        disk_view = _show(disk, PAGE_SIZE)
        if page is None:
            cache_view = "（无缓存页）"
            state = "-"
        else:
            cache_view = _show(bytes(page.data), PAGE_SIZE)
            tag = []
            tag.append(page.state)
            if page.redirtied:
                tag.append("redirty")
            if page.invalid:
                tag.append("INVALID→SIGBUS")
            if page.mmap_refs:
                tag.append(f"mmap×{page.mmap_refs}")
            state = ",".join(tag)
        print(f"  │ page[{index}] phys={phys}")
        print(f"  │   进程内 cache : {cache_view}  [{state}]")
        print(f"  │   模拟磁盘块   : {disk_view}")
    print("  └──────────────────────────────────────────────")
    print()


def banner(text: str) -> None:
    bar = "═" * 64
    print(f"\n{bar}\n  {text}\n{bar}")


def step(n: int, text: str) -> None:
    print(f"\n[{n:02d}] {text}")
