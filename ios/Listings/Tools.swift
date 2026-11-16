import SwiftUI
import VisionKit

// MARK: - Scanning tote labels and SKU stickers

/// What a scanned code opens. Tote labels and SKU stickers carry a QR code with the page's address
/// (…/totes/A5, …/items/MV-00920); a typed or printed SKU or tote code works too.
enum ScanTarget: Hashable, Identifiable {
    case tote(String), item(String)
    var id: String { switch self { case .tote(let c): return "t" + c; case .item(let s): return "i" + s } }

    static func from(_ text: String) -> ScanTarget? {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if let url = URL(string: t), url.scheme != nil {
            let parts = url.path.split(separator: "/").map(String.init)
            if let i = parts.firstIndex(of: "totes"), i + 1 < parts.count { return .tote(parts[i + 1].uppercased()) }
            if let i = parts.firstIndex(of: "items"), i + 1 < parts.count { return .item(parts[i + 1].uppercased()) }
            return nil
        }
        let up = t.uppercased()
        if up.range(of: #"^(MV-?)?\d{1,5}$"#, options: .regularExpression) != nil { return .item(up) }
        if up.range(of: #"^([A-Z]\d{1,3}|OT|UN)$"#, options: .regularExpression) != nil { return .tote(up) }
        return nil
    }
}

/// The camera, looking for a QR code or barcode; the first one that means something is handed back.
struct ScannerView: UIViewControllerRepresentable {
    let found: (ScanTarget) -> Void

    func makeUIViewController(context: Context) -> DataScannerViewController {
        let vc = DataScannerViewController(recognizedDataTypes: [.barcode()], qualityLevel: .fast,
                                           isHighlightingEnabled: true)
        vc.delegate = context.coordinator
        try? vc.startScanning()
        return vc
    }
    func updateUIViewController(_ vc: DataScannerViewController, context: Context) {}
    func makeCoordinator() -> Coordinator { Coordinator(found: found) }

    final class Coordinator: NSObject, DataScannerViewControllerDelegate {
        let found: (ScanTarget) -> Void
        var done = false
        init(found: @escaping (ScanTarget) -> Void) { self.found = found }
        func dataScanner(_ scanner: DataScannerViewController, didAdd items: [RecognizedItem], allItems: [RecognizedItem]) {
            guard !done else { return }
            for item in items {
                if case .barcode(let code) = item, let text = code.payloadStringValue, let target = ScanTarget.from(text) {
                    done = true
                    UINotificationFeedbackGenerator().notificationOccurred(.success)
                    found(target)
                    return
                }
            }
        }
    }
}

struct ScanSheet: View {
    @Environment(\.dismiss) private var dismiss
    let found: (ScanTarget) -> Void
    @State private var typed = ""
    var body: some View {
        NavigationStack {
            VStack {
                if DataScannerViewController.isSupported && DataScannerViewController.isAvailable {
                    ScannerView { t in dismiss(); found(t) }.ignoresSafeArea(edges: .bottom)
                } else {
                    ContentUnavailableView("No scanner here", systemImage: "qrcode.viewfinder",
                                           description: Text("This device can't scan (or camera access is off). Type a SKU or tote instead."))
                }
                HStack {
                    TextField("Or type a SKU or tote", text: $typed).textFieldStyle(.roundedBorder)
                        .textInputAutocapitalization(.characters).autocorrectionDisabled()
                    Button("Open") { if let t = ScanTarget.from(typed) { dismiss(); found(t) } }
                        .disabled(ScanTarget.from(typed) == nil)
                }.padding()
            }
            .navigationTitle("Scan a label or sticker")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Cancel") { dismiss() } }
        }
    }
}

/// A scan button for a tab's toolbar: scanning a tote label opens the tote, a SKU sticker the item.
struct ScanToOpen: ViewModifier {
    @State private var scanning = false
    @State private var target: ScanTarget?
    @State private var page: String?
    @State private var label: ToteCode?
    func body(content: Content) -> some View {
        content
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button { scanning = true } label: { Image(systemName: "qrcode.viewfinder") }.accessibilityLabel("Scan")
                }
            }
            .sheet(isPresented: $scanning) { ScanSheet { target = $0 } }
            .sheet(item: $label) { PrintSheet(kind: .labels, codes: [$0.code]) }
            .task {
                #if DEBUG
                // Simulator checks: -debugOpen <tote, SKU or label address> opens it as a scan would.
                if let text = UserDefaults.standard.string(forKey: "debugOpen") {
                    UserDefaults.standard.removeObject(forKey: "debugOpen")
                    target = ScanTarget.from(text)
                    page = ["sales", "activity", "people", "checks", "relists"].contains(text) ? text : nil
                    if text.hasPrefix("label:") { label = ToteCode(code: String(text.dropFirst(6))) }
                }
                #endif
            }
            .navigationDestination(item: $page) { p in
                switch p {
                case "sales": SalesView()
                case "activity": ActivityView()
                case "people": PeopleView()
                case "relists": RelistsView()
                default: ChecksView()
                }
            }
            .navigationDestination(item: $target) { t in
                switch t {
                case .tote(let code): ToteDetail(code: code)
                case .item(let sku): ItemDetail(sku: sku)
                }
            }
    }
}
struct ToteCode: Identifiable { let code: String; var id: String { code } }
extension View { func scanToOpen() -> some View { modifier(ScanToOpen()) } }

// MARK: - Acting on several items at once

/// The actions the website's tick-and-act bar has, for the ticked items. All or nothing.
struct BulkBar: View {
    @EnvironmentObject var session: Session
    let skus: [String]
    let done: (String) -> Void
    @State private var askTote = false
    @State private var tote = ""
    @State private var problem: String?
    @State private var printing = false

    var body: some View {
        VStack(spacing: 6) {
            if let problem { Text(problem).font(.caption).foregroundStyle(.red) }
            HStack {
                Text("\(skus.count) ticked").font(.callout.bold())
                Spacer()
                Menu {
                    Button("Move to a tote…") { askTote = true }
                    Button("Mark missing") { act(["action": "missing"]) }
                    Button("Found") { act(["action": "found"]) }
                    Menu("Set status") {
                        ForEach(statuses, id: \.self) { s in Button(label(s)) { act(["action": "status", "status": s]) } }
                    }
                    Menu("Suggest a lower price") {
                        ForEach([10, 20, 30], id: \.self) { p in Button("\(p)% lower") { act(["action": "drop", "percent": p]) } }
                    }
                    Button("Print SKU stickers") { printing = true }
                } label: { Label("Act on \(skus.count)", systemImage: "ellipsis.circle").bold() }
                .disabled(skus.isEmpty)
            }
        }
        .padding()
        .background(.bar)
        .alert("Move \(skus.count) items to", isPresented: $askTote) {
            TextField("Tote, e.g. A5", text: $tote).textInputAutocapitalization(.characters)
            Button("Move") { act(["action": "move", "tote": tote]); tote = "" }
            Button("Cancel", role: .cancel) {}
        }
        .sheet(isPresented: $printing) { PrintSheet(kind: .stickers, codes: skus.sorted()) }
    }

    func act(_ body: [String: Any]) {
        Task {
            var b = body
            b["skus"] = skus
            problem = await session.run {
                struct R: Codable { let done: String }
                done(try await API.shared.send("POST", "/items/bulk", b, as: R.self).done)
            }
        }
    }
}

/// A list of items that can be ticked: tap Select, tick rows, then act on them from the bar.
struct SelectableItems: View {
    let items: [Item]
    @Binding var selecting: Bool
    @Binding var selected: Set<String>
    var body: some View {
        ForEach(items) { item in
            if selecting {
                Button { if selected.contains(item.sku) { selected.remove(item.sku) } else { selected.insert(item.sku) } } label: {
                    HStack {
                        Image(systemName: selected.contains(item.sku) ? "checkmark.circle.fill" : "circle").font(.title2)
                        ItemRow(item: item)
                    }
                }.foregroundStyle(.primary)
            } else {
                NavigationLink { ItemDetail(sku: item.sku) } label: { ItemRow(item: item) }
            }
        }
    }
}

// MARK: - Tote tools

/// Combine other totes into this one.
struct CombineSheet: View {
    @EnvironmentObject var session: Session
    @Environment(\.dismiss) private var dismiss
    let code: String
    let done: (String) -> Void
    @State private var others = ""
    @State private var problem: String?
    var codes: [String] { others.uppercased().split(whereSeparator: { $0 == " " || $0 == "," }).map(String.init) }
    var body: some View {
        NavigationStack {
            Form {
                ProblemRow(text: problem)
                Section {
                    TextField("Other totes, e.g. C6 D2", text: $others).textInputAutocapitalization(.characters).autocorrectionDisabled()
                } footer: { Text("Everything in them moves into \(code), and each move is recorded.") }
                Button("Combine into \(code)") { Task { await combine() } }.disabled(codes.isEmpty)
            }
            .navigationTitle("Combine into \(code)")
            .toolbar { Button("Cancel") { dismiss() } }
        }
    }
    func combine() async {
        problem = await session.run {
            struct R: Codable { let into: String; let moved: Int }
            let r: R = try await API.shared.send("POST", "/totes/consolidate", ["codes": [code] + codes, "into": code])
            done("Moved \(r.moved) items into \(r.into).")
            dismiss()
        }
    }
}

struct ScrapItem: Codable, Hashable { let sku: String; let title: String?; let status: String; let why: String? }
struct ScrapPlan: Codable { let items: [ScrapItem]; let batches: [String]; let kept: [ScrapItem] }

/// Admins: delete a test or mistaken tote's never-listed items, after typing its code.
struct ScrapSheet: View {
    @EnvironmentObject var session: Session
    @Environment(\.dismiss) private var dismiss
    let code: String
    let done: (String) -> Void
    @State private var plan: ScrapPlan?
    @State private var confirm = ""
    @State private var problem: String?
    var body: some View {
        NavigationStack {
            Form {
                ProblemRow(text: problem)
                Text("For test totes and mistakes. Items that were never listed are deleted with their drafts and photos. \(code) stays, empty. This can't be undone.")
                    .font(.callout)
                if let plan {
                    if !plan.items.isEmpty {
                        Section("\(plan.items.count) deleted") {
                            ForEach(plan.items, id: \.sku) { Text("\($0.sku)  \($0.title ?? "(no title)")").font(.callout) }
                        }
                    }
                    if !plan.kept.isEmpty {
                        Section("These stay") {
                            ForEach(plan.kept, id: \.sku) { Text("\($0.sku): \($0.why ?? "")").font(.callout) }
                        }
                    }
                    if plan.items.isEmpty && plan.batches.isEmpty {
                        Text("Nothing in \(code) can be scrapped.").foregroundStyle(.secondary)
                    } else {
                        Section {
                            TextField("Type \(code) to confirm", text: $confirm).textInputAutocapitalization(.characters).autocorrectionDisabled()
                            Button("Scrap \(code)", role: .destructive) { Task { await scrap() } }
                                .disabled(confirm.uppercased() != code)
                        }
                    }
                }
            }
            .navigationTitle("Scrap \(code)")
            .toolbar { Button("Cancel") { dismiss() } }
            .task { problem = await session.run { plan = try await API.shared.get("/totes/\(API.part(code))/scrap") } }
        }
    }
    func scrap() async {
        problem = await session.run {
            let r: ScrapPlan = try await API.shared.send("POST", "/totes/\(API.part(code))/scrap", ["confirm": code])
            done("Scrapped \(r.items.count) items from \(code)." + (r.kept.isEmpty ? "" : " \(r.kept.count) stayed."))
            dismiss()
        }
    }
}
