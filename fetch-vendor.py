#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Baixa as dependencias de terceiros (ffmpeg.wasm) para ./vendor/, conferindo o SHA-256 de
cada arquivo contra vendor-manifest.json. Arquivo com hash diferente e descartado.

Uso:  python fetch-vendor.py
So usa a biblioteca padrao do Python. O server.py serve ./vendor/ apenas com hash valido.
"""
import hashlib
import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
VENDOR = os.path.join(ROOT, "vendor")
MANIFEST = os.path.join(ROOT, "vendor-manifest.json")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    with open(MANIFEST, encoding="utf-8") as f:
        files = json.load(f)["files"]
    bad = 0
    for rel, meta in files.items():
        dst = os.path.join(VENDOR, *rel.split("/"))
        if os.path.isfile(dst) and sha256_file(dst) == meta["sha256"]:
            print("  ok     %s" % rel)
            continue
        print("  baixa  %s ..." % rel, end=" ", flush=True)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".part"
        h = hashlib.sha256()
        with urllib.request.urlopen(meta["url"], timeout=60) as r, open(tmp, "wb") as out:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
                out.write(chunk)
        if h.hexdigest() != meta["sha256"]:
            os.remove(tmp)
            print("HASH DIFERENTE (descartado)")
            bad += 1
            continue
        os.replace(tmp, dst)
        print("ok")
    if bad:
        print("\n%d arquivo(s) com hash invalido. Nada foi instalado para eles." % bad)
        return 1
    print("\nPronto: vendor/ verificado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
