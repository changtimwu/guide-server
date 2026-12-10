// MockTrader: a fake order-entry app used to test the RPA runner safely.
// No network, no real orders. Native AppKit, so it exposes a normal macOS accessibility tree.
//
// Build: ./mock-app/build.sh   → mock-app/build/MockTrader.app
import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    var window: NSWindow!
    let symbolField = NSTextField()
    let qtyField = NSTextField()
    let priceField = NSTextField()
    let buyButton = NSButton(title: "買進", target: nil, action: nil)
    let closedCheckbox = NSButton(checkboxWithTitle: "模擬休市", target: nil, action: nil)
    let resultLabel = NSTextField(labelWithString: "就緒")
    let ordersLabel = NSTextField(wrappingLabelWithString: "")
    var orders: [String] = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        window = NSWindow(contentRect: NSRect(x: 200, y: 200, width: 420, height: 380),
                          styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "MockTrader"

        let status = NSTextField(labelWithString: "已登入 (模擬帳戶)")
        status.identifier = NSUserInterfaceItemIdentifier("login_status")

        configure(symbolField, id: "order_symbol", placeholder: "代號", label: "代號")
        configure(qtyField, id: "order_qty", placeholder: "數量", label: "數量")
        configure(priceField, id: "order_price", placeholder: "價格", label: "價格")

        buyButton.identifier = NSUserInterfaceItemIdentifier("buy_button")
        buyButton.target = self
        buyButton.action = #selector(buyPressed)
        buyButton.bezelStyle = .rounded

        closedCheckbox.identifier = NSUserInterfaceItemIdentifier("sim_market_closed")

        resultLabel.identifier = NSUserInterfaceItemIdentifier("order_result")
        ordersLabel.identifier = NSUserInterfaceItemIdentifier("order_history")
        ordersLabel.setAccessibilityLabel("委託紀錄")

        let form = NSGridView(views: [
            [NSTextField(labelWithString: "代號"), symbolField],
            [NSTextField(labelWithString: "數量"), qtyField],
            [NSTextField(labelWithString: "價格"), priceField],
        ])
        form.column(at: 1).width = 200

        let stack = NSStackView(views: [status, form, buyButton, closedCheckbox, resultLabel,
                                        NSTextField(labelWithString: "委託紀錄:"), ordersLabel])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 12
        stack.edgeInsets = NSEdgeInsets(top: 20, left: 20, bottom: 20, right: 20)
        window.contentView = stack
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func configure(_ f: NSTextField, id: String, placeholder: String, label: String) {
        f.identifier = NSUserInterfaceItemIdentifier(id)
        f.placeholderString = placeholder
        f.setAccessibilityLabel(label)
    }

    private func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Quit MockTrader", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        NSApp.mainMenu = main
    }

    @objc func buyPressed() {
        let symbol = symbolField.stringValue.trimmingCharacters(in: .whitespaces)
        let qty = qtyField.stringValue.trimmingCharacters(in: .whitespaces)
        let price = priceField.stringValue.trimmingCharacters(in: .whitespaces)

        if closedCheckbox.state == .on {
            let alert = NSAlert()
            alert.messageText = "目前休市"
            alert.informativeText = "市場已收盤，無法下單。"
            alert.addButton(withTitle: "好")
            alert.beginSheetModal(for: window) { _ in self.resultLabel.stringValue = "休市，未下單" }
            return
        }
        guard !symbol.isEmpty, Int(qty) != nil, Double(price) != nil else {
            resultLabel.stringValue = "欄位錯誤"
            return
        }
        let alert = NSAlert()
        alert.messageText = "確認委託"
        alert.informativeText = "買進 \(symbol) 數量 \(qty) 價格 \(price)"
        alert.addButton(withTitle: "確認送出")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { resp in
            if resp == .alertFirstButtonReturn {
                let no = self.orders.count + 1
                self.orders.append("#\(no) 買進 \(symbol) x\(qty) @ \(price)")
                self.ordersLabel.stringValue = self.orders.joined(separator: "\n")
                self.resultLabel.stringValue = "委託成功 #\(no)"
            } else {
                self.resultLabel.stringValue = "已取消"
            }
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
