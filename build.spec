
# -*- mode: python ; coding: utf-8 -*-
"""
调货助手 PyInstaller 打包配置
"""

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(SPECPATH).resolve()
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.version import APP_VERSION
from scripts.build_identity import write_identity, windows_version_info
identity = write_identity(PROJECT_ROOT, Path(workpath))

# Resolve DLLs only from this Python/Qt installation and Windows. External
# toolchains (for example Poppler) can supply incompatible names such as
# icuuc.dll, which otherwise get bundled instead of the Windows ICU runtime.
from PyQt6.QtCore import QLibraryInfo
from PyInstaller.utils.hooks import collect_data_files

windows_root = Path(os.environ.get('SystemRoot', r'C:\Windows'))
os.environ['PATH'] = os.pathsep.join([
    QLibraryInfo.path(QLibraryInfo.LibraryPath.BinariesPath),
    str(Path(sys.base_prefix)),
    str(windows_root / 'System32'),
    str(windows_root),
])

block_cipher = None

a = Analysis(
    ['run.py'],
    pathex=[str(PROJECT_ROOT)],
    binaries=[],
    datas=[(identity, '.')] + collect_data_files('pypinyin', includes=['*.json']),
    hiddenimports=[
        'PyQt6',
        'PyQt6.QtCore',
        'PyQt6.QtGui',
        'PyQt6.QtWidgets',
        'openpyxl',
        'PIL',
        'PIL._tkinter_finder',
        'src.ui',
        'src.ui.style',
        'src.ui.dialogs',
        'src.ui.quote_panel',
        'src.ui.product_tab',
        'src.ui.record_tab',
        'src.ui.customer_tab',
        'src.ui.supplier_tab',
        'src.ui.finance_tab',
        'src.ui.finance_dialogs',
        'src.ui.display_labels',
        'src.ui.utils',
        'src.models',
        'src.models.connection',
        'src.models.migrations',
        'src.models.schema',
        'src.models.queries',
        'src.models.repositories',
        'src.models.finance_queries',
        'src.models.finance_repository',
        'src.services',
        'src.services.exceptions',
        'src.services.database_service',
        'src.services.finance_service',
        'src.services.inventory_service',
        'src.services.ledger_posting_service',
        'src.services.order_service',
        'src.services.party_service',
        'src.services.payment_service',
        'src.services.product_service',
        'src.services.reconciliation_service',
        'src.services.return_service',
        'src.utils',
        'src.utils.money',
        'src.utils.tax',
        'src.utils.excel_export',
        'src.utils.follow_up',
        'src.utils.image_gen',
        'src.utils.json_export',
        'src.utils.monthly_report',
        'src.utils.remote_diagnose',
        'src.utils.shipment_flow',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='StockMate',
    version=windows_version_info(APP_VERSION),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,  # 不显示控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None  # 这里可以添加 .ico 图标文件路径
)

