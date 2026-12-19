#!/usr/bin/env python3
"""一键构建 ESP32-C3 MicroPython 固件（内置 HTTP/WS/MQTT RPC）。

默认流程：
  1. 检查/安装系统构建依赖（Linux + apt 且 root 时自动安装）
  2. 克隆 MicroPython v1.29.0（浅克隆）
  3. 克隆 ESP-IDF v5.5.2（含子模块），必要时执行 install.sh esp32c3
  4. 复制 src/mod_mdot.c、src/mod_mdot.h、src/rpc.py、src/mdot.py 并自动打补丁
  5. 导出 ESP-IDF 环境，编译 mpy-cross 与 ports/esp32 (ESP32_GENERIC_C3)
  6. 输出 bin 到 prebuilt/ESP32_GENERIC_C3_rpc_v1.29.0.bin

用法：
  python3 build.py
  ./build.sh
  python3 build.py --workdir ~/.cache/mpy_rpc_firmware --jobs 16
  python3 build.py --mp-dir /root/mp --idf-dir /root/esp-idf --skip-install
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

MP_REPO = "https://github.com/micropython/micropython.git"
MP_TAG = "v1.29.0"
IDF_REPO = "https://github.com/espressif/esp-idf.git"
IDF_TAG = "v5.5.2"
BOARD = "ESP32_GENERIC_C3"
OUT_NAME = "ESP32_GENERIC_C3_rpc_v1.29.0.bin"

# 4~5 个 broker 稳定运行所需的 lwIP 配置（5 broker 最坏 11 sockets，留 1 个余量）
SDKCONFIG_OVERRIDES = {
    "CONFIG_LWIP_MAX_SOCKETS": "12",
    "CONFIG_LWIP_MAX_ACTIVE_TCP": "16",
    "CONFIG_LWIP_TCP_SND_BUF_DEFAULT": "2920",
    "CONFIG_LWIP_TCP_WND_DEFAULT": "2920",
    "CONFIG_APP_REPRODUCIBLE_BUILD": "y",
}
REPRO_DATE_EPOCH = os.environ.get("SOURCE_DATE_EPOCH", "1767225600")  # 2026-01-01 UTC

APT_PACKAGES = [
    "git", "make", "gcc", "g++", "cmake", "ninja-build", "python3",
    "python3-venv", "python3-pip", "wget", "flex", "bison", "gperf",
    "ccache", "libffi-dev", "libssl-dev", "libusb-1.0-0", "dfu-util",
]


def log(msg):
    print("[build] " + msg, flush=True)


def run(cmd, cwd=None, env=None, check=True):
    if isinstance(cmd, (list, tuple)):
        shown = " ".join(str(x) for x in cmd)
        shell = False
    else:
        shown = cmd
        shell = True
    log("$ " + shown)
    proc = subprocess.run(cmd, cwd=cwd, env=env, shell=shell)
    if check and proc.returncode != 0:
        raise SystemExit("命令失败（exit=%d）: %s" % (proc.returncode, shown))
    return proc.returncode


def ensure_system_deps():
    needed = ["git", "make", "gcc", "cmake", "ninja", "python3"]
    missing = [x for x in needed if shutil.which(x) is None]
    if not missing:
        return
    log("缺少构建依赖: " + ", ".join(missing))
    if shutil.which("apt-get") is None or os.geteuid() != 0:
        raise SystemExit(
            "请先安装依赖（Debian/Ubuntu）:\n"
            "  sudo apt-get update && sudo apt-get install -y "
            + " ".join(APT_PACKAGES)
        )
    run(["apt-get", "update"])
    run(["apt-get", "install", "-y"] + APT_PACKAGES)


def clone_repo(url, tag, dest, recursive=False):
    if dest.exists():
        if not (dest / ".git").exists() and not (dest / "ports").exists():
            raise SystemExit("目标目录存在但不是有效仓库: %s" % dest)
        log("复用已有目录: %s" % dest)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone", "--branch", tag, "--depth", "1"]
    if recursive:
        cmd += ["--recursive", "--shallow-submodules"]
    cmd += [url, str(dest)]
    log("克隆 %s (%s) -> %s" % (url, tag, dest))
    run(cmd)


def ensure_idf_tools(idf_dir, skip_install):
    if not (idf_dir / "tools" / "idf.py").exists():
        raise SystemExit("不是有效的 ESP-IDF 目录: %s" % idf_dir)
    if skip_install:
        log("跳过 ESP-IDF 工具安装（--skip-install）")
        return
    espressif = Path.home() / ".espressif"
    has_tools = (espressif / "tools").is_dir() and (espressif / "python_env").is_dir()
    if has_tools:
        log("检测到 ~/.espressif 已安装工具，跳过 install.sh")
        return
    log("安装 ESP-IDF 工具链（esp32c3），首次安装耗时较长...")
    run(["bash", "./install.sh", "esp32c3"], cwd=str(idf_dir))


def copy_sources(repo_root, mp_dir):
    src = repo_root / "src"
    port_dir = mp_dir / "ports" / "esp32"
    modules_dir = port_dir / "modules"
    if not port_dir.is_dir():
        raise SystemExit("找不到 MicroPython ESP32 port: %s" % port_dir)
    modules_dir.mkdir(exist_ok=True)
    for name in ("mod_mdot.c", "mod_mdot.h"):
        shutil.copy2(src / name, port_dir / name)
    shutil.copy2(src / "rpc.py", modules_dir / "rpc.py")
    shutil.copy2(src / "mdot.py", modules_dir / "mdot.py")
    log("已复制源码到 %s" % port_dir)


def patch_cmake(mp_dir):
    path = mp_dir / "ports" / "esp32" / "esp32_common.cmake"
    text = path.read_text(encoding="utf-8")
    if "mod_mdot.c" in text:
        log("esp32_common.cmake 已包含 mod_mdot.c，跳过补丁")
        return
    m = re.search(r"list\(APPEND MICROPY_SOURCE_PORT\b", text)
    if not m:
        raise SystemExit("esp32_common.cmake 中找不到 MICROPY_SOURCE_PORT")
    end = text.find(")", m.end())
    if end < 0:
        raise SystemExit("esp32_common.cmake 解析失败")
    line_start = text.rfind("\n", 0, end)
    insert_at = line_start + 1 if line_start >= 0 else end
    text = text[:insert_at] + "    mod_mdot.c\n" + text[insert_at:]
    path.write_text(text, encoding="utf-8")
    log("已补丁 esp32_common.cmake")


def patch_main_c(mp_dir):
    path = mp_dir / "ports" / "esp32" / "main.c"
    text = path.read_text(encoding="utf-8")
    changed = False
    if '#include "mod_mdot.h"' not in text:
        anchor = '#include "modnetwork.h"\n'
        if anchor not in text:
            raise SystemExit("main.c 中找不到 modnetwork.h include")
        text = text.replace(anchor, anchor + '#include "mod_mdot.h"\n', 1)
        changed = True
    if "mdot_deinit()" not in text:
        anchor = "soft_reset_exit:\n"
        if anchor not in text:
            raise SystemExit("main.c 中找不到 soft_reset_exit:")
        text = text.replace(anchor, anchor + "\n    mdot_deinit();\n", 1)
        changed = True
    if changed:
        path.write_text(text, encoding="utf-8")
        log("已补丁 main.c（include + soft_reset_exit 调用 mdot_deinit）")
    else:
        log("main.c 已包含 mdot 补丁，跳过")


def patch_sdkconfig(mp_dir):
    """把 lwIP socket/TCP 缓冲配置写入 boards/sdkconfig.base，并强制重新生成 sdkconfig。"""
    base = mp_dir / "ports" / "esp32" / "boards" / "sdkconfig.base"
    text = base.read_text(encoding="utf-8")
    new = text
    for key, val in SDKCONFIG_OVERRIDES.items():
        new = re.sub(r"(?m)^" + re.escape(key) + r"=.*\n?", "", new)
        if not new.endswith("\n"):
            new += "\n"
        new += "%s=%s\n" % (key, val)
    changed = new != text
    if changed:
        base.write_text(new, encoding="utf-8")
        log("已更新 boards/sdkconfig.base（lwIP sockets/TCP 缓冲）")
    build_dir = mp_dir / "ports" / "esp32" / ("build-" + BOARD)
    header = build_dir / "config" / "sdkconfig.h"
    need_reconfig = changed
    if header.exists():
        htext = header.read_text(encoding="utf-8", errors="ignore")
        for key, val in SDKCONFIG_OVERRIDES.items():
            expect = "1" if val == "y" else val
            if ("#define %s %s" % (key, expect)) not in htext:
                need_reconfig = True
                break
    else:
        need_reconfig = True
    if need_reconfig:
        for rel in ("sdkconfig", "submodules/sdkconfig", "config", "submodules/config"):
            p = build_dir / rel
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        log("已清理缓存的 sdkconfig，准备重新生成")


def build_firmware(mp_dir, idf_dir, jobs):
    script = (
        "set -e\n"
        "export IDF_PATH=%s\n"
        "export IDF_PATH_FORCE=1\n"
        '. "$IDF_PATH/export.sh" >/dev/null\n'
        "cd %s\n"
        "make -C ports/esp32 BOARD=%s submodules\n"
        "make -C mpy-cross -j%d\n"
        "make -C ports/esp32 BOARD=%s -j%d\n"
    ) % (
        _sh(str(idf_dir)),
        _sh(str(mp_dir)),
        BOARD,
        jobs,
        BOARD,
        jobs,
    )
    env = os.environ.copy()
    env["IDF_PATH"] = str(idf_dir)
    env["IDF_PATH_FORCE"] = "1"
    env["SOURCE_DATE_EPOCH"] = REPRO_DATE_EPOCH
    log("开始编译（jobs=%d，SOURCE_DATE_EPOCH=%s）..." % (jobs, REPRO_DATE_EPOCH))
    run(["bash", "-c", script], env=env)


def _sh(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def main(argv=None):
    repo_root = Path(__file__).resolve().parent
    default_work = os.environ.get(
        "MPY_RPC_WORKDIR", str(Path.home() / ".cache" / "mpy_rpc_firmware")
    )
    parser = argparse.ArgumentParser(description="一键构建 ESP32-C3 rpc 固件（内置 HTTP/WS/MQTT RPC）")
    parser.add_argument("--workdir", default=default_work,
                        help="环境目录（默认 ~/.cache/mpy_rpc_firmware）")
    parser.add_argument("--mp-dir", default=None,
                        help="复用已有 MicroPython v1.29.0 源码目录")
    parser.add_argument("--idf-dir", default=None,
                        help="复用已有 ESP-IDF v5.5.2 目录")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--skip-install", action="store_true",
                        help="跳过 ESP-IDF install.sh 工具安装")
    parser.add_argument("--clean", action="store_true",
                        help="删除 workdir 后从零开始")
    parser.add_argument("--out", default=None,
                        help="输出 bin 路径（默认 prebuilt/%s）" % OUT_NAME)
    args = parser.parse_args(argv)

    if os.name == "nt":
        raise SystemExit("请在 Linux（或 WSL）中运行；ESP-IDF 构建环境需 bash/export.sh")

    workdir = Path(args.workdir).expanduser().resolve()
    if args.clean:
        log("清理 workdir: %s" % workdir)
        shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True, exist_ok=True)

    mp_dir = Path(args.mp_dir).expanduser().resolve() if args.mp_dir else workdir / "micropython"
    idf_dir = Path(args.idf_dir).expanduser().resolve() if args.idf_dir else workdir / "esp-idf"

    ensure_system_deps()
    clone_repo(MP_REPO, MP_TAG, mp_dir, recursive=False)
    clone_repo(IDF_REPO, IDF_TAG, idf_dir, recursive=True)
    ensure_idf_tools(idf_dir, args.skip_install)
    copy_sources(repo_root, mp_dir)
    patch_cmake(mp_dir)
    patch_main_c(mp_dir)
    patch_sdkconfig(mp_dir)
    build_firmware(mp_dir, idf_dir, args.jobs)

    built = mp_dir / "ports" / "esp32" / ("build-" + BOARD) / "micropython.bin"
    if not built.exists():
        raise SystemExit("编译完成但找不到输出: %s" % built)
    out = Path(args.out).expanduser().resolve() if args.out else repo_root / "prebuilt" / OUT_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, out)
    size = out.stat().st_size
    digest = sha256_file(out)
    log("构建成功: %s" % out)
    log("大小: %d 字节" % size)
    log("sha256: %s" % digest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
