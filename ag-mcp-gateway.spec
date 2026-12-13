# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

# Keep optional cluster dependencies out even when freezing from a developer environment.
assets = Path(SPECPATH) / "gateway" / "assets"
local_data = []
for item in sorted(assets.iterdir()):
    if item.name.startswith("enterprise-admin."):
        continue
    target = Path("gateway/assets")
    if item.is_dir():
        target /= item.name
    local_data.append((str(item), str(target)))

a = Analysis(
    ['gateway/__main__.py'],
    pathex=[],
    binaries=[],
    datas=local_data,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "gateway.enterprise", "gateway.enterprise_admin", "gateway.enterprise_policy",
        "gateway.enterprise_store", "gateway.enterprise_telemetry", "gateway.oidc",
        "redis", "prometheus_client", "opentelemetry", "fakeredis",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='ag-mcp-gateway',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='ag-mcp-gateway',
)
