#!/usr/bin/env python3
"""Generate a patched NapCat bundle from the exact pinned production build."""
import argparse
import hashlib
from pathlib import Path

BASE_SHA256 = "7967149b1c4f3d30e0506c842f84b7b925c2d361e3c9c75ebf0d4ff24dbdedaa"
REFRESH_START = "  refreshQRCode: async function() {\n    const t = Ve.QQQRCodeURL;\n"
REFRESH_END = '\n  }\n};\nvar rf = '
RECONNECT = '''      if (!o.isLogined) {
        de.setQQLoginPhase("generating_qrcode");
        const u = t.getQRCodePicture();
        e.logWarn("[Core] [Login] 登录服务重连完成，正在获取二维码", { requested: u, msfStatus: t.getMsfStatus() });
      }'''
RECONNECT_PATCH = '''      if (!o.isLogined) {
        const phase = de.getQQLoginPhase();
        if (phase === "reconnecting") de.setQQLoginPhase("offline");
        if (["reconnecting", "offline", "waiting_qrcode", "generating_qrcode"].includes(phase)) {
          await de.refreshQRCode().catch(() => e.logWarn("[Core] [Login] 重连后的二维码请求未完成，请通过管理界面重试"));
        }
      }'''
# Older authorization and auto-login paths are deliberately outside the patch.
EXPIRY = '''    o.isLogined || (e.logError("[Core] [Login] Login Error,ErrType: ", u, " ErrCode:", d), u === 1 && d === 3 && (de.setQQLoginError("二维码已过期，请刷新"), t.getQRCodePicture()));'''
EXPIRY_PATCH = '''    if (!o.isLogined) {
      e.logError("[Core] [Login] Login Error,ErrType: ", u, " ErrCode:", d);
      if (u === 1 && d === 3 && ["waiting_qrcode", "qrcode_scanned", "offline"].includes(de.getQQLoginPhase())) {
        de.setQQLoginError("二维码已过期，请刷新");
        de.setQQLoginPhase("waiting_qrcode");
        void de.refreshQRCode().catch(() => e.logWarn("[Core] [Login] 二维码已过期，请通过管理界面重试"));
      }
    }'''


def replace_once(source, original, patched):
    if source.count(original) != 1:
        raise ValueError("Patch anchor was missing or ambiguous")
    return source.replace(original, patched, 1)


def patch(data):
    if hashlib.sha256(data).hexdigest() != BASE_SHA256:
        raise ValueError("Unexpected NapCat bundle. Only the verified 4.18.42 build is supported")
    source = data.decode("utf-8")
    if source.count(REFRESH_START) != 1:
        raise ValueError("QR function anchor was missing or ambiguous")
    start = source.index(REFRESH_START)
    end = source.index(REFRESH_END, start) + len('\n  }')
    snippet = Path(__file__).with_name("qr_refresh.cjs").read_text(encoding="utf-8")
    factory = snippet.split('module.exports = ', 1)[1].strip().removesuffix(';')
    source = source[:start] + '  refreshQRCode: (' + factory + ')(Ve)' + source[end:]
    source = replace_once(source, RECONNECT, RECONNECT_PATCH)
    return replace_once(source, EXPIRY, EXPIRY_PATCH).encode("utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.resolve() == args.source.resolve():
        parser.error("Use a separate output to preserve the rollback bundle")
    try:
        args.output.write_bytes(patch(args.source.read_bytes()))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
