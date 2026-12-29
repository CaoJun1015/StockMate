"""Window-local keyboard routing and daily business table registration."""
from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import (QApplication, QComboBox, QAbstractSpinBox, QLineEdit, QTextEdit,
                             QPlainTextEdit, QMenu, QTableWidget, QDialog, QMessageBox, QCheckBox)
from src.ui.tables import Browse, copy_selection, key_at
from src.ui.search import show_detail, SearchWindow, action_list
from src.models.search_queries import Hit, read_detail


class DraftDialog(QDialog):
    def snapshot(self):
        controls = (QLineEdit,QComboBox,QCheckBox,QTextEdit,QPlainTextEdit)
        return [(w.currentIndex(),w.currentText()) if isinstance(w,QComboBox) else
                w.isChecked() if isinstance(w,QCheckBox) else
                w.text() if isinstance(w,QLineEdit) else w.toPlainText()
                for w in self.findChildren(controls) if not w.isHidden() and
                not (hasattr(w,"isReadOnly") and w.isReadOnly())]

    def showEvent(self,event):
        super().showEvent(event)
        if not hasattr(self,"initial"):
            self.initial = self.snapshot()

    def reject(self):
        if getattr(self,"busy",False) or getattr(self,"_saving",False):
            return
        if hasattr(self,"initial") and self.initial != self.snapshot():
            if QMessageBox.question(self,"尚未保存","放弃本次输入并关闭？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        super().reject()


def setup_tables(main):
    p, q, r = main.product_tab, main.quote_panel, main.record_tab
    f, c, s = main.finance_tab, main.customer_tab, main.supplier_tab
    def change_order(sort):
        r.record_sort = sort
        r.refresh_records()

    def register(table, key, kind, *, find=None, sort=None, edit=None):
        def detail():
            number = key_at(table)
            if number:
                show_detail(main,kind,int(number),main.db_path)

        def actions():
            number = key_at(table)
            if not number:
                return []
            hit = Hit(kind,int(number),"")
            try:
                data = read_detail(main.db_path,kind,hit.number)
            except Exception as exc:
                from src import diagnostics
                diagnostics.handled(exc)
                main.statusBar().showMessage("无法读取可用操作，请刷新。",3000)
                return []
            def run(label):
                dialog = SearchWindow(main,main.db_path,detail_only=True,dispatch=main.dispatch_business)
                dialog.display(hit)
                main.dispatch_business(dialog,hit,label)
                dialog.deleteLater()
            result = [(label,lambda _, a=label:run(a)) for label in action_list(kind,data)]
            if edit:
                result.append(("编辑",edit))
            return result
        Browse(table,key,detail,actions,find=find,sort=sort)

    register(p.product_table,"models","机型",find=main.search_edit.setFocus,edit=p.on_edit_product)
    register(q.batch_table,"batches","批次")
    register(c.customer_table,"customers","客户",find=c.customer_search.setFocus,edit=c.on_edit_customer_from_table)
    register(c.customer_history_table,"customer-history","报价")
    register(s.supplier_table,"suppliers","供应商",find=s.supplier_search.setFocus,edit=s.on_edit_supplier_from_table)
    register(s.supplier_history_table,"supplier-history","批次")
    register(r.record_table,"quotes","报价",find=r.record_search.setFocus,sort=change_order)
    register(f.receivable_table,"ar","客户")
    register(f.payable_table,"ap","供应商")
    Browse(f.daily_table,"finance",lambda:f._show_entry_detail(f.daily_table))
    Browse(f.audit_table,"audit",lambda:f._show_entry_detail(f.audit_table),find=f.audit_keyword.setFocus)
    Browse(f.accounts_table,"accounts")
    Browse(f.profit_table,"profit")
    f.data_changed.connect(lambda: main.refresh_after_write() if main.tabs.currentIndex()!=4
                           else r.refresh_records(defer_refresh=True))


class Keys(QObject):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Type.KeyPress or obj is not QApplication.focusWidget():
            return False
        m = self.main
        if not (obj is m or m.isAncestorOf(obj)):
            return False
        if QApplication.activePopupWidget():
            return False
        win = obj.window()
        key, mod = event.key(), event.modifiers()
        if (mod == Qt.KeyboardModifier.ControlModifier and
                ((key == Qt.Key.Key_C and isinstance(obj,(QLineEdit,QTextEdit,QPlainTextEdit,QAbstractSpinBox,QComboBox)))
                 or (key in (Qt.Key.Key_N,Qt.Key.Key_K) and isinstance(obj,(QTextEdit,QPlainTextEdit))))):
            return False
        table = obj if isinstance(obj,QTableWidget) and hasattr(obj,"browse") else None
        if mod == Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_C and table:
                copy_selection(table, row=table.browse.row_selected or table.currentColumn()<0 or table.isColumnHidden(table.currentColumn()))
            elif key == Qt.Key.Key_F and isinstance(win,SearchWindow) and not win.detail_only:
                win.edit.setFocus()
                win.edit.selectAll()
            elif key == Qt.Key.Key_F and table:
                table.browse.lookup()
            elif key == Qt.Key.Key_F and hasattr(win,"keyword"):
                win.keyword.setFocus()
            elif key == Qt.Key.Key_F and win is m:
                f = m.finance_tab
                if m.tabs.currentIndex()==4:
                    page = f.section_tabs.currentWidget()
                    tables = page.findChildren(QTableWidget)
                    if tables:
                        tables[-1].browse.lookup()
                    else:
                        f.section_tabs.setCurrentIndex(4)
                        f.audit_keyword.setFocus()
                else:
                    field = (m.search_edit,m.customer_tab.customer_search,m.supplier_tab.supplier_search,
                             m.record_tab.record_search)[m.tabs.currentIndex()]
                    field.setFocus()
                    field.selectAll()
            elif key == Qt.Key.Key_K and win is m:
                m.open_search()
            elif key == Qt.Key.Key_N and win is m:
                self.new(obj)
            elif key == Qt.Key.Key_K and isinstance(win,SearchWindow):
                win.edit.setFocus()
            else:
                return False
        elif mod == Qt.KeyboardModifier.NoModifier and key == Qt.Key.Key_F5:
            if win is m:
                m._refresh_selected_tab(m.tabs.currentIndex())
            elif hasattr(win, "refresh_here"):
                win.refresh_here()
            elif isinstance(win,SearchWindow):
                if win.detail_only:
                    win.refresh_detail()
                else:
                    win.query()
            else:
                return False
        else:
            return False
        return True

    def new(self, obj):
        m = self.main
        index = m.tabs.currentIndex()
        panel = m.quote_panel
        if index == 0 and (obj is panel.batch_table or obj in (panel.add_batch_btn,panel.movement_btn,panel.return_batch_btn,panel.refresh_batch_btn,panel.del_batch_btn)):
            panel.on_add_batch()
        elif index == 3 or (index==0 and panel.isAncestorOf(obj)):
            if panel.allow_discard():
                panel.reset_form()
                m.tabs.setCurrentIndex(0)
                (panel.quote_price_spin if panel.current_product_id else m.search_edit).setFocus()
        elif index == 0:
            m.product_tab.on_add_product()
        elif index == 1:
            m.customer_tab.on_add_customer()
        elif index == 2:
            m.supplier_tab.on_add_supplier()
        else:
            f = m.finance_tab
            if not f.refresh_error.isHidden():
                f.refresh_error.setFocus()
                return
            if not f.setup_banner.isHidden():
                m.statusBar().showMessage("请先启用经营记账。",3000)
                return
            if obj in (f.receivable_table,f.payable_table):
                customer = obj is f.receivable_table
                if key_at(obj):
                    (f._receive if customer else f._pay)(int(key_at(obj)))
                else:
                    f._choose_party(customer)
                return
            menu = QMenu(m)
            menu.addAction("客户收款",lambda:f._choose_party(True))
            menu.addAction("供应商付款",lambda:f._choose_party(False))
            menu.addAction("记收入",lambda:f._manual_entry("income"))
            menu.addAction("记费用",lambda:f._manual_entry("expense"))
            menu.addAction("账户转账",f._transfer)
            menu.exec(obj.mapToGlobal(obj.rect().center()))
