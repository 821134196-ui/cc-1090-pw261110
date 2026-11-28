"""模拟磁盘层：一个持久化的块设备 + 持久化的 inode 元数据。

关键的耐久性边界（对应真实 Linux 的行为）：
  * block_write() 完成后，该块的 *内容* 已经在"磁盘"上，断电不丢；
  * persist_meta()（对应 fsync 落 inode）之前，文件大小 / 块映射等元数据
    只活在内存里，断电后回到上一次 persist_meta() 的状态；
  * 已写入但被元数据"遮住"的块不会被任何正常读路径看到，只能从原始块设备
    偷看（dump_raw），用来演示"磁盘上残留旧页"。
"""

from __future__ import annotations

import json
import os


class SimDisk:
    def __init__(self, dirpath: str):
        self.dirpath = dirpath
        os.makedirs(dirpath, exist_ok=True)
        self.block_path = os.path.join(dirpath, "blocks.bin")
        self.meta_path = os.path.join(dirpath, "meta.json")
        # 块设备：按块号定长寻址，写过的块才存在，未写过的块读回零。
        self.blocks: dict[int, bytes] = {}
        # 内存里的"最新"元数据。
        self.meta: dict = {"files": {}, "next_fid": 1}
        self.block_size = 0
        self._load()

    # ---------- 块设备 ----------

    def block_read(self, block_no: int, block_size: int) -> bytes:
        return self.blocks.get(block_no, b"\x00" * block_size)

    def block_write(self, block_no: int, data: bytes) -> None:
        # 模拟一次同步块 IO：返回即"已落盘"，断电不丢。
        data = bytes(data)
        self.blocks[block_no] = data
        self.block_size = len(data)
        # 注意不能用 a 模式：追加模式下 seek 被忽略，会把块写到文件尾，
        # 旧位置上的内容永远覆盖不掉。已存在则 r+b 定址覆写，否则新建。
        mode = "r+b" if os.path.exists(self.block_path) else "w+b"
        with open(self.block_path, mode) as f:
            f.seek(block_no * len(data))
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

    # ---------- 元数据 ----------

    def reserve_fid(self, name: str) -> int:
        """新建文件只在内存占一个 fid；磁盘 inode 在首次 fsync 才出现。"""
        fid = self.meta["next_fid"]
        self.meta["next_fid"] += 1
        return fid

    def lookup(self, name: str) -> dict | None:
        """磁盘 inode 视图：只反映上次 persist_meta() 持久化的内容。"""
        return self.meta["files"].get(name)

    def persist_file_meta(self, name: str, fid: int, size: int,
                          block_map: dict[int, int]) -> None:
        """fsync 时把内存 inode 的大小与块映射推到磁盘 inode。"""
        self.meta["files"][name] = {
            "fid": fid,
            "size": size,
            "block_map": {str(k): v for k, v in block_map.items()},
        }

    def persist_meta(self) -> None:
        """对应 fsync 中 inode 元数据落盘这一步。

        块内容在 block_write 时已经持久化，这里只把文件大小 / 块映射
        写进 meta.json（真实文件系统里这一步是写 inode / journal）。
        """
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.meta, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.meta_path)

    # ---------- 掉电 / 重启 ----------

    def power_off(self) -> None:
        """掉电：块设备保留（已完成的块 IO 都在），未落盘元数据丢失。

        真实机器上 page cache 属于易失 RAM，断电即无；本进程里的内核对象
        由调用方直接丢弃，这里只负责把"磁盘"留在一个自洽的状态。
        """
        # 显式不调用 persist_meta()：内存元数据的最新改动不写回。
        pass

    def _load(self) -> None:
        if os.path.exists(self.meta_path):
            with open(self.meta_path, encoding="utf-8") as f:
                self.meta = json.load(f)
        self._raw_image = b""
        if os.path.exists(self.block_path):
            with open(self.block_path, "rb") as f:
                self._raw_image = f.read()

    def load_blocks(self, block_size: int) -> None:
        """重启后按给定块大小把块设备镜像切回内存字典。"""
        self.block_size = block_size
        self.blocks = {}
        for off in range(0, len(self._raw_image), block_size):
            chunk = self._raw_image[off:off + block_size]
            if len(chunk) < block_size:
                chunk = chunk + b"\x00" * (block_size - len(chunk))
            self.blocks[off // block_size] = chunk
        self._raw_image = b""
