"""Contextual shortcuts that always return to the existing service-backed forms."""
from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import QApplication, QInputDialog, QMessageBox
from src import diagnostics
from src.models.queries import list_products
from src.models.search_queries import read_detail
from src.ui.search import show_detail, action_list
from src.ui.tables import position, restore_position, restore_key
from src.ui.payment_flow import run_payment
from src.utils.money import format_yuan, cents_to_decimal


def statement(parent, owner):
    from src.ui.dialogs import StatementDialog
    dialog = StatementDialog(parent)
    index = dialog.customer_combo.findData(owner)
    if index < 0:
        QMessageBox.warning(parent, "客户不可用", "请核对原客户。")
        return
    dialog.customer_combo.setCurrentIndex(index)
    dialog._query()
    dialog.exec()


def saved_choice(parent, title, text, actions):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    buttons = {box.addButton(label, QMessageBox.ButtonRole.ActionRole):label for label in actions}
    finish = box.addButton("完成", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(finish)
    box.exec()
    return buttons.get(box.clickedButton())


def after_ship(tab, number, message):
    data = read_detail(tab.inventory_service.db_path, "报价", number)
    actions = []
    if data["customer_id"] and not data["deleted_at"]:
        if data["due"]:
            actions.append("登记收款")
        actions.append("客户对账单")
    choice = saved_choice(tab, "出库完成", f"{message}\n报价 #{number}　待收 {format_yuan(data['due'],decimals=2)}", actions)
    if choice == "登记收款":
        run_payment(tab, tab.payment_service, tab.main.refresh_after_write,
                    customer=True,owner_id=data["customer_id"],quote_id=number)
    elif choice:
        statement(tab,data["customer_id"])


def after_receipt(panel, saved):
    number, paid = saved
    data = read_detail(panel.inventory_service.db_path, "批次", number)
    owner = data["supplier_id"]
    actions = ["继续入库"]
    if owner and not data["deleted_at"]:
        if data["due"] and not paid:
            actions.append("登记付款")
        actions.append("查看应付")
    label = "现付" if paid else "赊购"
    choice = saved_choice(panel,"入库完成",f"批次 #{number}　已入库 {data['quantity']} 台 · {label}\n"
                          f"本批次待付 {format_yuan(data['due'], decimals=2)}",actions)
    if choice == "登记付款":
        panel.window().finance_tab._pay(owner)
    elif choice == "查看应付":
        show_detail(panel, "供应商",owner,panel.inventory_service.db_path)
    return choice == "继续入库", owner


def choose_model(parent):
    options = {f"#{p['id']}　" + " ".join(p[k] or "" for k in ("series","cpu","ram","storage","gpu")):p["id"]
               for p in list_products()}
    if not options:
        QMessageBox.information(parent,"选择机型","请先新增机型。")
        return
    chosen, ok = QInputDialog.getItem(parent,"选择机型","输入或选择机型并核对编号",list(options),0,True)
    if ok:
        if chosen not in options:
            QMessageBox.warning(parent,"未选择机型","请从候选中选择有效机型。")
        return options.get(chosen)


def output_quote(panel, data, image):
    from src.utils.image_gen import generate_single_quote_card
    specs = {k:data["model"][k] or "" for k in ("series","cpu","ram","storage","gpu","screen","note")}
    name = next((h.label for h in data["links"] if h.kind=="客户"),"")
    price = cents_to_decimal(data["quote_price_cents"])
    quantity = data["quote_quantity"]
    if image:
        path = generate_single_quote_card(**specs,customer_name=name,quote_quantity=quantity,
            quote_price=f"¥ {price:,.2f}",total_price=f"¥ {price*quantity:,.2f}")
        return f"图片已生成　{path}"
    QApplication.clipboard().setText(panel._format_quote_text(specs,price,name,quantity))
    return "已复制报价"


def remember(main):
    panel = main.quote_panel
    return (main.tabs.currentIndex(),main.search_edit.text(),position(main.product_tab.product_table),
            position(panel.batch_table), panel.batch_table.browse.search, panel.batch_table.browse.date_filter)


def resume(main):
    state = main.return_state
    if not state:
        return
    if main.return_model and not main.quote_panel.allow_discard():
        return
    index, keyword, product, batch, search, period = state
    main.return_state = None
    main.return_btn.hide()
    main.finance_tab.section_tabs.setCurrentIndex(main.return_finance)
    if not main.return_model:
        main.tabs.setCurrentIndex(index)
        if main.return_search:
            main.open_search()
        return
    main.quote_panel.reset_form()
    with QSignalBlocker(main.search_edit):
        main.search_edit.setText(keyword)
    main.product_tab.refresh_product_list()
    table = main.quote_panel.batch_table
    table.browse.search = search
    table.browse.filter(period)
    if not restore_position(main.product_tab.product_table,product):
        main.product_tab.product_table.setCurrentCell(-1,-1)
        main.quote_panel.clear_product()
        if product[0] is not None:
            main.statusBar().showMessage("原机型已不在当前列表，请核对筛选条件。",4000)
    elif batch[0] is None:
        table.setCurrentCell(-1,-1)
    elif not restore_position(table,batch):
        main.statusBar().showMessage("原批次已不在当前列表，请核对筛选条件。",4000)
    main.tabs.setCurrentIndex(index)
    if main.return_search:
        main.open_search()


def dispatch(main, dialog, hit, label):
    try:
        data = read_detail(main.db_path, hit.kind, hit.number)
        if label not in action_list(hit.kind, data):
            dialog.display(hit)
            dialog.feedback.setText("记录已变化，请重新核对。")
            return
        panel = main.quote_panel
        if label in ("复制报价","生成报价图片"):
            dialog.feedback.setText(output_quote(panel,data,label=="生成报价图片"))
            return
        if label == "对账单":
            statement(dialog,hit.number)
            return
        if label in ("采购入库","新建报价"):
            pid = hit.number if hit.kind=="机型" else data["product_id"] if hit.kind=="批次" else choose_model(dialog)
            if pid is None or not panel.allow_discard():
                return
        if main.return_state is None:
            main.return_state = remember(main)
            main.return_model = False
            main.return_finance = main.finance_tab.section_tabs.currentIndex()
            main.return_search = not dialog.detail_only
        main.return_btn.setText("‹ 返回搜索" if main.return_search else "‹ 返回原页")
        main.return_btn.show()
        dialog.accept()
        if label in ("采购入库","新建报价"):
            main.return_model = True
            panel.reset_form()
            main.tabs.setCurrentIndex(0)
            main.search_edit.clear()
            main.product_tab.refresh_product_list()
            panel.batch_table.browse.search = ""
            panel.batch_table.browse.filter("")
            if not restore_key(main.product_tab.product_table, str(pid),1):
                raise ValueError("机型已不可用")
            main.product_tab.on_product_selected()
            if hit.kind=="批次" and not restore_key(panel.batch_table, hit.number):
                raise ValueError("批次已不可用")
            if label=="采购入库":
                panel.receive_for(pid,hit.number if hit.kind=="供应商" else None)
            else:
                if hit.kind=="客户":
                    idx = panel.customer_combo.findData(hit.number)
                    if idx < 0:
                        raise ValueError("客户已不可用")
                    panel.customer_combo.setCurrentIndex(idx)
                panel.quote_price_spin.setFocus()
        elif label=="办理出库":
            main.tabs.setCurrentIndex(3)
            main.record_tab.ship_by_id(hit.number)
        else:
            main.tabs.setCurrentIndex(4)
            main.finance_tab.section_tabs.setCurrentIndex(2)
            if hit.kind=="报价":
                run_payment(main,main.record_tab.payment_service,main.refresh_after_write,
                            customer=True,owner_id=data["customer_id"],quote_id=hit.number)
            else:
                (main.finance_tab._pay if hit.kind=="供应商" else main.finance_tab._receive)(hit.number)
    except Exception as exc:
        number = diagnostics.handled(exc)
        QMessageBox.warning(main,"请核对业务记录",f"无法继续操作。已保存的业务请先核对原单，勿重复提交。\n{exc}\n错误编号 {str(number)[:8]}")
