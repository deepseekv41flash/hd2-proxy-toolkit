"""单实例闸门：同一台机器上只允许一个引擎实例。

## 为什么需要（缺陷记录）

`engine.json` 是 GUI/CLI 的**唯一发现入口**（里面有控制面端口与随机 token）。
一个隐含假设一直没被强制：*"第二个实例根本绑不上，所以状态文件不会被别人写"*。
这个假设**不成立** —— 监听地址是 `(ip, port)`，控制面端口也能由 profile/CLI 改：

* 换网卡 / 多网卡 / 指定 `--listen-ip` ⇒ 第二个实例能绑成功；
* `--control-port`、`profile.control_port`，或第一个实例是 `--no-control` 起的 ⇒ 控制面也能绑成功。

于是一个"不该活着"的第二实例跑起来了，`write_state()` 把 `engine.json` 换成它的端口和 token
⇒ 正在运行的那个实例的 token 只存在内存里，再也取不回来，GUI 与 CLI 全部 **401**；
更糟的是 GUI 若把"读不到状态"当成"没在跑"，用户会再点一次启动，滚雪球。

（现场：2026-11-20 pid 15656 的状态文件被 pid 35152 覆盖，`engine.json.bak-20261120-1227` 留档。）

## 做法

状态目录里放一把**进程级锁**（Windows `msvcrt.locking` / POSIX `flock`）：

* 拿不到锁 ⇒ 已有实例在跑，**直接拒绝启动**（退出码 4），并打印持有者 pid 与发现入口；
* 锁随进程消失由操作系统自动释放 ⇒ 不会留下"残留锁文件要人手动清"的坑；
* 锁文件里写持有者 pid 与启动时间，只为报错时能说人话。

调试时确实要同时跑两个（例如两个网卡各跑一份）可用 `--allow-multi` 跳过闸门，
此时第二个实例**不会**抢 `engine.json`，而是写 `engine.<pid>.json`（见 `control.write_state`）。
"""

import os
from pathlib import Path

from . import paths

# 锁字节**不能**落在信息区：Windows 的 `msvcrt.locking` 是字节范围锁，被锁的字节
# 连读都会被拒（实测另一个进程 read 直接 PermissionError）——那样"谁的锁"就永远读不出来。
# 所以信息写文件头，锁加在 4096 偏移（允许锁到 EOF 之后）。
_INFO_OFFSET = 0
_LOCK_OFFSET = 4096


class InstanceLockBusy(RuntimeError):
    """已有实例持锁。`holder_pid` / `holder_path` 是尽力而为的读数（可能为 0/空）。"""

    def __init__(self, holder_pid=0, holder_started="", path=None):
        self.holder_pid = int(holder_pid or 0)
        self.holder_started = str(holder_started or "")
        self.path = str(path or "")
        super().__init__("另一个引擎实例正在运行（pid=%s）" % (self.holder_pid or "?"))


class InstanceLock:
    """独占锁句柄。`acquire()` 成功返回自身，失败抛 :class:`InstanceLockBusy`。"""

    def __init__(self, path=None):
        self.path = Path(path) if path else paths.instance_lock_file()
        self._fd = None
        self.holder_pid = 0
        self.holder_started = ""

    # ---- 读取持有者信息（失败一律当没有） ----------------------------------
    def _read_holder(self):
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return 0, ""
        pid, _, started = text.partition(" ")
        try:
            return int(pid), started.strip()
        except (TypeError, ValueError):
            return 0, ""

    # ---- 加锁 / 解锁 -------------------------------------------------------
    def acquire(self):
        if self._fd is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            pid, started = self._read_holder()
            os.close(fd)
            raise InstanceLockBusy(pid, started, self.path) from None
        self._fd = fd
        self._write_holder()
        return self

    def _write_holder(self):
        import time
        try:
            os.lseek(self._fd, _INFO_OFFSET, os.SEEK_SET)
            os.truncate(self._fd, 0)
            os.write(self._fd, ("%d %s" % (os.getpid(),
                                           time.strftime("%Y-%m-%dT%H:%M:%S"))).encode("ascii"))
            os.fsync(self._fd)
        except OSError:
            pass          # 写不进持有者信息不影响"锁已拿到"这个事实

    def release(self):
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()
        return False


def acquire(path=None) -> InstanceLock:
    """拿单实例锁；已有实例在跑时抛 :class:`InstanceLockBusy`。"""
    return InstanceLock(path).acquire()
