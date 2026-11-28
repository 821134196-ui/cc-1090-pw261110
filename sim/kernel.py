"""本地页缓存（page cache）模型：普通写与 mmap 写共用同一份缓存页。

对应真实 Linux 的核心语义：

1. 普通 buffered write（pwrite）和共享 mmap 的存储页（store）最终都落到
   同一个 page cache 页上；两个入口改同一页的不同字节时，修改在页内合并，
   互不覆盖。
2. 回写（writeback）开始时对页内容拍快照交给块设备；回写进行中页被再次
   改写会重新置脏，回写完成只清"本次快照对应的那一次脏"，不会把新写冲掉。
3. truncate 与回写相撞时必须等回写结束（内核 inode_dio_wait /
   truncate_inode_page 的序列化），然后再摘除页；被 mmap 钉住、又落在新
   EOF 之外的页标记为失效，之后访问得到 SIGBUS，而不是把缓存里已确认的
   写静默回滚。
4. 直接 IO（O_DIRECT）绕过页缓存读块设备，因此能看到"读者仍读到旧页"：
   缓存里是新数据、磁盘上还是回写前的旧内容。
5. 掉电后整个 page cache（易失 RAM）消失，只剩块设备内容 + 上次 fsync
   落盘的元数据。

为了让输出可读，教学模型把页大小设为 64 字节（真实机器通常是 4096），
所有机制与页大小无关。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .simdisk import SimDisk

PAGE_SIZE = 64

CLEAN = "clean"
DIRTY = "dirty"
WRITEBACK = "writeback"


class BusError(Exception):
    """对应访问被 truncate 失效的 mmap 页时内核送来的 SIGBUS。"""


@dataclass
class Page:
    fid: int
    index: int
    data: bytearray
    state: str = CLEAN
    # 回写进行中时，交给块设备的那份快照（新改动不进快照）。
    wb_snapshot: bytes | None = None
    # 回写期间页是否又被写过（需要再置脏、再回写一次）。
    redirtied: bool = False
    # 被多少个共享 mmap 映射钉住。
    mmap_refs: int = 0
    # truncate 后落在 EOF 之外：页还在（被映射钉着），但访问即 SIGBUS。
    invalid: bool = False

    @property
    def key(self) -> tuple[int, int]:
        return (self.fid, self.index)


@dataclass
class _File:
    fid: int
    name: str
    # VFS inode 的内存视图：write/truncate 立即改这里。
    # 磁盘 inode 的持久视图由 SimDisk.meta 持有，只在 fsync 时推进。
    size: int = 0
    block_map: dict[int, int] = field(default_factory=dict)


class Kernel:
    """一个装着 page cache 的"内核"。"""

    def __init__(self, disk: SimDisk):
        self.disk = disk
        self.pages: dict[tuple[int, int], Page] = {}
        self.files: dict[str, _File] = {}
        self.events: list[str] = []
        # 块设备物理块号由内核全局分配，绝不能每个文件各自从 0 起，
        # 否则不同文件的页会别名到同一个磁盘块互相覆盖。
        self._next_phys = 0

    def log(self, msg: str) -> None:
        self.events.append(msg)
        print(f"        · {msg}")

    # ---------- 文件与块映射 ----------

    def create(self, name: str) -> None:
        fid = self.disk.reserve_fid(name)
        self.files[name] = _File(fid=fid, name=name)

    def _file(self, name: str) -> _File:
        return self.files[name]

    def _phys_block(self, f: _File, logical: int) -> int:
        # 块映射只保存在内存 inode；磁盘 inode 里的映射要等 fsync。
        if logical not in f.block_map:
            phys = self._next_phys
            self._next_phys += 1
            f.block_map[logical] = phys
        return f.block_map[logical]

    def _get_page(self, f: _File, index: int) -> Page:
        key = (f.fid, index)
        page = self.pages.get(key)
        if page is None:
            phys = self._phys_block(f, index)
            data = bytearray(self.disk.block_read(phys, PAGE_SIZE))
            page = Page(fid=f.fid, index=index, data=data)
            self.pages[key] = page
        return page

    # ---------- 普通 buffered 写（write(2) / pwrite） ----------

    def pwrite(self, name: str, offset: int, payload: bytes,
               who: str = "普通写") -> None:
        f = self._file(name)
        end = offset + len(payload)
        first, last = offset // PAGE_SIZE, (end - 1) // PAGE_SIZE
        for cursor in range(offset, end):
            index, pos = divmod(cursor, PAGE_SIZE)
            page = self._get_page(f, index)
            page.data[pos] = payload[cursor - offset]
            self._mark_dirty(page, who)
        if end > f.size:
            f.size = end
        span = f"page[{first}]" if first == last else f"page[{first}..{last}]"
        self.log(f"{who}: pwrite off={offset} len={len(payload)} -> {span}")

    def _mark_dirty(self, page: Page, who: str) -> None:
        if page.state == WRITEBACK:
            if not page.redirtied:
                self.log(f"{who}: 回写进行中，页({page.fid},{page.index}) "
                         f"被重新置脏（redirty，快照不受影响）")
            page.redirtied = True
        else:
            page.state = DIRTY

    # ---------- 共享 mmap ----------

    def mmap(self, name: str, shared: bool = True) -> "MMap":
        f = self._file(name)
        m = MMap(kernel=self, f=f, shared=shared)
        npages = (f.size + PAGE_SIZE - 1) // PAGE_SIZE
        for index in range(npages):
            page = self._get_page(f, index)
            if shared:
                page.mmap_refs += 1
        self.log(f"mmap({name}, {'MAP_SHARED' if shared else 'MAP_PRIVATE'})"
                 f" 钉住 {npages} 页")
        return m

    def store_byte(self, page: Page, pos: int, value: int, who: str) -> None:
        if page.invalid:
            raise BusError(f"页({page.fid},{page.index}) 已被 truncate 失效")
        page.data[pos] = value
        self._mark_dirty(page, who)

    # ---------- 读路径：缓存读 vs 直接 IO ----------

    def pread(self, name: str, offset: int, length: int) -> bytes:
        """buffered read：只看 page cache（进程内可见内容）。"""
        f = self._file(name)
        length = min(length, max(0, f.size - offset))
        out = bytearray()
        for cursor in range(offset, offset + length):
            index, pos = divmod(cursor, PAGE_SIZE)
            page = self._get_page(f, index)
            if page.invalid:
                raise BusError("缓存页已失效")
            out.append(page.data[pos])
        return bytes(out)

    def direct_read(self, name: str, offset: int, length: int) -> bytes:
        """O_DIRECT 读：绕过 page cache，直接读块设备（磁盘上的内容）。

        用内存里的 EOF 限定可读范围，但数据来源是磁盘而不是缓存——
        这正是"另一个读者仍看到旧页"的观察窗口。
        """
        f = self._file(name)
        length = min(length, max(0, f.size - offset))
        out = bytearray()
        for cursor in range(offset, offset + length):
            index, pos = divmod(cursor, PAGE_SIZE)
            phys = f.block_map.get(index)
            if phys is None:
                out.append(0)
            else:
                out.append(self.disk.block_read(phys, PAGE_SIZE)[pos])
        return bytes(out)

    # ---------- 回写：拆成"开始 / 完成"，才能把交错序列钉死 ----------

    def writeback_start(self, name: str, index: int,
                        who: str = "flush 线程") -> Page:
        f = self._file(name)
        page = self._get_page(f, index)
        assert page.state == DIRTY, f"页 {index} 不是脏页: {page.state}"
        page.state = WRITEBACK
        page.wb_snapshot = bytes(page.data)
        page.redirtied = False
        phys = self._phys_block(f, index)
        # 快照在回写开始那一刻就固定，之后页怎么改都与本次 IO 无关。
        self.disk.block_write(phys, page.wb_snapshot)
        self.log(f"{who}: 回写开始 page[{index}]，快照已提交块 IO "
                 f"(phys={phys})")
        return page

    def writeback_complete(self, page: Page, who: str = "flush 线程") -> None:
        page.wb_snapshot = None
        if page.redirtied:
            page.state = DIRTY
            page.redirtied = False
            self.log(f"{who}: 回写完成 page[{page.index}]，但期间被重写，"
                     f"页保持 dirty，需要再回写一次（新写没有被快照覆盖）")
        else:
            page.state = CLEAN
            self.log(f"{who}: 回写完成 page[{page.index}] -> clean")

    def writeback_all(self, name: str, who: str = "fsync") -> None:
        f = self._file(name)
        dirty = [p for p in self.pages.values()
                 if p.fid == f.fid and p.state == DIRTY]
        inflight = [self.writeback_start(name, p.index, who) for p in dirty]
        for p in inflight:
            self.writeback_complete(p, who)

    def _wait_writeback(self, f: _File) -> None:
        wait = [p for p in self.pages.values()
                if p.fid == f.fid and p.state == WRITEBACK]
        for p in wait:
            self.log(f"truncate 撞上回写：等待 page[{p.index}] 的块 IO 结束"
                     f"（内核串行化，不能直接摘页）")
            self.writeback_complete(p, "truncate 等待")

    # ---------- truncate ----------

    def truncate(self, name: str, new_size: int) -> None:
        f = self._file(name)
        self._wait_writeback(f)

        if new_size > f.size:
            # 扩展：填零（真实文件系统是延迟零页，这里直接建页）。
            for cursor in range(f.size, new_size):
                index, pos = divmod(cursor, PAGE_SIZE)
                page = self._get_page(f, index)
                page.data[pos] = 0
                page.state = DIRTY
        else:
            last = (new_size - 1) // PAGE_SIZE if new_size else -1
            for page in list(self.pages.values()):
                if page.fid != f.fid:
                    continue
                if page.index > last:
                    # 整页落在新 EOF 之外。
                    f.block_map.pop(page.index, None)
                    if page.mmap_refs > 0:
                        page.invalid = True
                        self.log(f"truncate: page[{page.index}] 被 mmap 钉住，"
                                 f"保留但标记失效，再访问 -> SIGBUS")
                    else:
                        del self.pages[page.key]
                        self.log(f"truncate: 回收 page[{page.index}]"
                                 f"（脏页直接丢弃，不发起回写；块映射摘除）")
                elif page.index == last and new_size % PAGE_SIZE != 0:
                    # 末页只截掉尾巴：清零尾部并立即回写，保证磁盘内容
                    # 与新 EOF 一致。
                    for pos in range(new_size % PAGE_SIZE, PAGE_SIZE):
                        page.data[pos] = 0
                    page.state = DIRTY
                    self.writeback_start(name, last, "truncate 尾部")
                    self.writeback_complete(
                        self.pages[(f.fid, last)], "truncate 尾部")

        f.size = new_size
        self.log(f"truncate: 内存 EOF -> {new_size}（磁盘 inode 大小要等 "
                 f"fsync 才改）")

    # ---------- fsync / 掉电 ----------

    def fsync(self, name: str) -> None:
        f = self._file(name)
        self.writeback_all(name, who="fsync")
        # 数据块已在回写时落盘；这里把内存 inode 的大小 / 块映射
        # 推进磁盘 inode，形成新的耐久点。
        self.disk.persist_file_meta(name, f.fid, f.size, f.block_map)
        self.disk.persist_meta()
        self.log(f"fsync({name}): 数据 + inode 元数据全部落盘，"
                 f"耐久点已推进到 EOF={f.size}")

    def drop_caches(self) -> None:
        """模拟 echo 3 > drop_caches：干净页丢弃，脏页 / 被映射页保留。"""
        dropped = 0
        kept = 0
        for key in list(self.pages):
            p = self.pages[key]
            if p.state == DIRTY or p.mmap_refs > 0 or p.invalid:
                kept += 1
            else:
                del self.pages[key]
                dropped += 1
        self.log(f"drop_caches: 丢弃 {dropped} 个干净页，"
                 f"保留 {kept} 页（脏 / 被映射 / 失效）")


class MMap:
    def __init__(self, kernel: Kernel, f: _File, shared: bool):
        self.kernel = kernel
        self.f = f
        self.shared = shared
        self.closed = False

    def _page(self, offset: int) -> Page:
        if self.closed:
            raise BusError("映射已解除")
        if offset >= self.f.size:
            raise BusError(
                f"访问 off={offset}：在 EOF={self.f.size} 之外"
                "（真实内核发 SIGBUS），不建立缓存页")
        index, pos = divmod(offset, PAGE_SIZE)
        page = self.kernel._get_page(self.f, index)
        if page.invalid:
            raise BusError(
                f"访问 off={offset}：页已被 truncate 标记失效"
                "（真实内核发 SIGBUS）")
        return page

    def __getitem__(self, offset: int) -> int:
        page = self._page(offset)
        _, pos = divmod(offset, PAGE_SIZE)
        return page.data[pos]

    def __setitem__(self, offset: int, value: int) -> None:
        if not self.shared:
            raise BusError("本演示只使用 MAP_SHARED 存储路径")
        page = self._page(offset)
        _, pos = divmod(offset, PAGE_SIZE)
        self.kernel.store_byte(page, pos, value, who="mmap 存储")

    def msync(self) -> None:
        self.kernel.writeback_all(self.f.name, who="msync")

    def munmap(self) -> None:
        if self.closed:
            return
        self.closed = True
        for page in self.kernel.pages.values():
            if page.fid == self.f.fid and page.mmap_refs > 0:
                page.mmap_refs -= 1
        self.kernel.log(f"munmap({self.f.name}): 解除映射，缓存页本身保留"
                        f"（munmap 不等于丢弃数据）")
