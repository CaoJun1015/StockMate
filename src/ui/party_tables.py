"""Shared contact list and read-only history widgets for customers and suppliers."""
from PyQt6.QtWidgets import (
    QAbstractItemView, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from src.ui.utils import refreshing_table


def _table(headers):
    table = QTableWidget()
    table.setAlternatingRowColors(True)
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.horizontalHeader().setStretchLastSection(True)
    return table


def build_party_tables(parent, label, history_title, headers, *, add, delete, clicked, timer):
    layout = QVBoxLayout(parent)
    buttons = QHBoxLayout()
    for text, style, action in (("+ 新增", "primaryBtn", add), ("删除", "dangerBtn", delete)):
        button = QPushButton(text + label)
        button.setObjectName(style)
        button.clicked.connect(action)
        buttons.addWidget(button)
    buttons.addStretch()
    search = QLineEdit()
    search.setObjectName("globalSearch")
    search.setPlaceholderText(f"搜索{label}...")
    search.textChanged.connect(lambda: timer.start())
    buttons.addWidget(search)
    layout.addLayout(buttons)

    contacts = _table(["ID", "名称", "微信", "QQ", "电话", "备注"])
    contacts.setColumnHidden(0, True)
    contacts.cellClicked.connect(clicked)
    layout.addWidget(contacts)

    group = QGroupBox(history_title)
    contents = QVBoxLayout(group)
    stats = QLabel(f"请选择{label}查看{history_title}")
    stats.setObjectName("summaryLabel")
    contents.addWidget(stats)
    history = _table(headers)
    contents.addWidget(history)
    layout.addWidget(group)
    return search, contacts, stats, history


def fill_contacts(table, records):
    with refreshing_table(table, key_column=0):
        table.setRowCount(len(records))
        for row, party in enumerate(records):
            table.setItem(row, 0, QTableWidgetItem(str(party["id"])))
            table.setItem(row, 1, QTableWidgetItem(party["name"]))
            for column, field in enumerate(("wechat", "qq", "phone", "note"), start=2):
                table.setItem(row, column, QTableWidgetItem(party.get(field, "")))
        if not hasattr(table, "browse"):
            table.resizeColumnsToContents()
