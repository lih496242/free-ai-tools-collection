#!/usr/bin/env python3
"""Generate example archives: bad.zip (escapes) and clean.zip (safe)."""
import os
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))


def symlink_entry(zf, name, target):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = 0o120777 << 16
    zf.writestr(info, target)


with zipfile.ZipFile(os.path.join(HERE, "bad.zip"), "w") as zf:
    zf.writestr("ok.txt", "looks fine")
    zf.writestr("../evil.txt", "lands outside dest/")
    zf.writestr("..\\..\\evil2.txt", "backslash traversal (Windows)")
    symlink_entry(zf, "link", "/etc")
    zf.writestr("link/cron.d/evil", "writes through the symlink")

with zipfile.ZipFile(os.path.join(HERE, "clean.zip"), "w") as zf:
    zf.writestr("报告/总结.txt", "中文名没问题")
    zf.writestr("a/../b.txt", "internal .. folds back inside")
    zf.writestr("docs/readme.txt", "readme")
    symlink_entry(zf, "link", "docs/readme.txt")

print("wrote bad.zip and clean.zip")
