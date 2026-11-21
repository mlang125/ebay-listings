import SwiftUI

let statuses = ["PENDING", "LISTED", "BOUGHT", "LABEL_PRINTED", "PACKAGED", "SENT_TO_POST_OFFICE", "DELIVERED",
                "CANCELLED", "RETURNED", "ENDED", "SKIPPED"]

func label(_ status: String) -> String { status.replacingOccurrences(of: "_", with: " ").capitalized }

/// eBay's condition codes in the website's words; anything else (older imports) as it is.
func conditionLabel(_ c: String) -> String {
    let names = ["NEW": "New", "NEW_OTHER": "New other / open box", "NEW_WITH_DEFECTS": "New with defects",
                 "LIKE_NEW": "Like new", "CERTIFIED_REFURBISHED": "Certified refurbished", "SELLER_REFURBISHED": "Seller refurbished",
                 "USED_EXCELLENT": "Used / pre-owned", "USED_VERY_GOOD": "Used: very good", "USED_GOOD": "Used: good",
                 "USED_ACCEPTABLE": "Used: acceptable", "FOR_PARTS_OR_NOT_WORKING": "For parts or not working"]
    return names[c] ?? c
}

struct ItemsView: View {
    @State private var query = ""
    @State private var status = "ON_HAND"
    var body: some View {
        NavigationStack {
            ItemList(title: "Items", filters: ["status": status], query: query)
                .searchable(text: $query, prompt: "SKU or words in the title")
                .scanToOpen()
                .toolbar {
                    Picker("Status", selection: $status) {
                        Text("On hand").tag("ON_HAND"); Text("Missing").tag("MISSING"); Text("Any").tag("")
                        ForEach(statuses, id: \.self) { Text(label($0)).tag($0) }
                    }
                }
        }
    }
}

struct ItemList: View {
    @EnvironmentObject var session: Session
    let title: String
    var filters: [String: String] = [:]
    var query = ""
    @State private var items: [Item] = []
    @State private var total = 0
    @State private var problem: String?
    @State private var selecting = false
    @State private var selected: Set<String> = []
    @State private var done: String?

    var body: some View {
        List {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green).font(.callout) }
            if total > items.count { Text("Showing \(items.count) of \(total)").font(.caption).foregroundStyle(.secondary) }
            SelectableItems(items: items, selecting: $selecting, selected: $selected)
        }
        .navigationTitle(title)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button(selecting ? "Done" : "Select") { selecting.toggle(); selected = [] }.disabled(items.isEmpty)
            }
            if selecting {
                ToolbarItem(placement: .bottomBar) {
                    Button(selected.count == items.count ? "Untick all" : "Tick all") {
                        selected = selected.count == items.count ? [] : Set(items.map(\.sku))
                    }
                }
            }
        }
        .safeAreaInset(edge: .bottom) {
            if selecting && !selected.isEmpty {
                BulkBar(skus: Array(selected)) { message in done = message; selected = []; selecting = false; Task { await load() } }
            }
        }
        .refreshable { await load() }
        .task(id: "\(filters)\(query)") { await load() }
    }

    func load() async {
        var parts = URLComponents()
        parts.queryItems = filters.filter { !$0.value.isEmpty }.map { URLQueryItem(name: $0.key, value: $0.value) }
            + (query.isEmpty ? [] : [URLQueryItem(name: "q", value: query)]) + [URLQueryItem(name: "limit", value: "200")]
        problem = await session.run {
            let r: ItemsReply = try await API.shared.get("/items?" + (parts.percentEncodedQuery ?? ""))
            items = r.items; total = r.total
        }
    }
}

struct ItemRow: View {
    let item: Item
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Text(item.sku).font(.caption.monospaced())
                Text(label(item.status)).font(.caption).foregroundStyle(.secondary)
                if item.missingSince != nil { Text("missing").font(.caption).foregroundStyle(.red) }
                Spacer()
                Text(item.tote ?? "?").font(.caption.bold())
            }
            Text(item.title ?? "(no title)").lineLimit(2)
            if let p = item.price { Text(money(p)).font(.caption).foregroundStyle(.secondary) }
        }
    }
}

/// One item: where it is, what happened to it, and everything a person can change about it.
struct ItemDetail: View {
    @EnvironmentObject var session: Session
    let sku: String
    @State private var full: ItemFullReply?
    @State private var tote = ""
    @State private var notes = ""
    @State private var title = ""
    @State private var price = ""
    @State private var cost = ""
    @State private var costNote = ""
    @State private var suggest = ""
    @State private var applied = ""
    @State private var relistedAs = ""
    @State private var problem: String?
    @State private var done: String?
    @State private var printing = false

    var item: Item? { full?.item }
    var live: Bool { item?.status == "LISTED" }

    var body: some View {
        Form {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green) }
            if let item, let full {
                Section {
                    Text(item.title ?? "(no title)").font(.headline)
                    LabeledContent("Status", value: label(item.status))
                    LabeledContent("Tote", value: item.tote ?? "unknown")
                    if let p = item.price { LabeledContent("Price", value: money(p)) }
                    if let q = item.quantity, q > 1 { LabeledContent("Units left", value: "\(q)") }
                    if let c = item.condition { LabeledContent("Condition", value: conditionLabel(c)) }
                    if let d = item.daysListed { LabeledContent("Days listed", value: "\(d)") }
                    if let id = item.listingId, let url = URL(string: "https://www.ebay.com/itm/\(id)") { Link("Listing \(id) on eBay", destination: url) }
                    if let r = item.relistedAs { NavigationLink("Relisted as \(r)") { ItemDetail(sku: r) } }
                    if item.missingSince != nil { Text("Missing since \(item.missingSince!.prefix(10))").foregroundStyle(.red) }
                }
                Section("Move") {
                    HStack {
                        TextField("Tote, e.g. A5", text: $tote).textInputAutocapitalization(.characters).autocorrectionDisabled()
                        Button("Move") { act("move", ["tote": tote]) }.disabled(tote.isEmpty)
                    }
                }
                Section {
                    Button("Print SKU sticker") { printing = true }
                    Button(item.missingSince == nil ? "Mark missing" : "Found it") { act("missing", ["missing": item.missingSince == nil]) }
                    Menu("Set status") {
                        ForEach(statuses, id: \.self) { s in Button(label(s)) { act("status", ["status": s]) } }
                    }
                }
                Section {
                    if let s = item.suggestedPrice { LabeledContent("Suggested price", value: money(s)) }
                    HStack {
                        TextField("Suggest a price", text: $suggest).keyboardType(.decimalPad)
                        Button("Suggest") { post("price-suggestion", ["price": Double(suggest) ?? 0], "Price suggestion recorded.") }
                            .disabled(Double(suggest) == nil)
                    }
                    HStack {
                        TextField("New price on eBay", text: $applied).keyboardType(.decimalPad)
                        Button("I changed it") { post("price-applied", ["price": Double(applied) ?? 0], "Recorded the new eBay price.") }
                            .disabled(Double(applied) == nil)
                    }
                } header: { Text("Price on eBay") } footer: { Text("Nothing is sent to eBay: change the price there, then record it here.") }
                Section {
                    if !live {
                        TextField("Title", text: $title, axis: .vertical)
                        TextField("Price", text: $price).keyboardType(.decimalPad)
                    }
                    TextField("Cost (empty = unknown)", text: $cost).keyboardType(.decimalPad)
                    TextField("Cost note", text: $costNote)
                    TextField("Notes", text: $notes, axis: .vertical)
                    Button("Save our records") { Task { await save() } }.disabled(edits.isEmpty)
                } header: { Text("Our records") } footer: { Text(live ? "Title and price are changed on eBay while it's listed." : "Changes our records only, not eBay.") }
                if ["CANCELLED", "RETURNED", "ENDED"].contains(item.status) && item.relistedAs == nil {
                    Section("Relisted") {
                        HStack {
                            TextField("Listed again as SKU", text: $relistedAs).textInputAutocapitalization(.characters).autocorrectionDisabled()
                            Button("Link") { post("relisted-as", ["sku": relistedAs], "Linked to \(relistedAs).") }.disabled(relistedAs.isEmpty)
                        }
                    }
                }
                if !full.sales.isEmpty {
                    Section("Sales") {
                        ForEach(full.sales, id: \.orderId) { s in
                            LabeledContent("\(s.createdAt?.prefix(10) ?? "")  \(s.status ?? "")", value: money(s.price))
                            if let t = s.tracking {
                                Text(t + (s.carrierStatus.map { ": " + $0 } ?? ": not scanned yet")).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
                if !full.listings.isEmpty {
                    Section("Listings") {
                        ForEach(full.listings, id: \.listingId) { l in
                            LabeledContent("\(l.listingId)", value: "\(l.listedAt?.prefix(10) ?? "")" + (l.endedAt.map { " to \($0.prefix(10))" } ?? ""))
                        }
                    }
                }
                Section("History") {
                    ForEach(Array(full.history.enumerated()), id: \.offset) { _, e in
                        VStack(alignment: .leading, spacing: 2) {
                            HStack {
                                Text(e.action.replacingOccurrences(of: "_", with: " ")).bold()
                                if let to = e.toStatus { Text("\(e.fromStatus.map(label) ?? "") → \(label(to))") }
                                Spacer()
                                Text(e.user ?? "(\(e.actor ?? ""))").foregroundStyle(.secondary)
                            }.font(.caption)
                            if let d = e.data, d != .null { Text(d.text).font(.caption2).foregroundStyle(.secondary) }
                            Text(e.at.replacingOccurrences(of: "T", with: " ").prefix(16)).font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
        .navigationTitle(sku)
        .refreshable { await load() }
        .task { await load() }
        .sheet(isPresented: $printing) { PrintSheet(kind: .stickers, codes: [item?.sku ?? sku]) }
    }

    /// Only the record fields that changed.
    var edits: [String: Any] {
        guard let item else { return [:] }
        var e: [String: Any] = [:]
        if notes != (item.notes ?? "") { e["notes"] = notes }
        if costNote != (item.costNote ?? "") { e["cost_note"] = costNote }
        if cost != (item.cost.map { String(format: "%.2f", $0) } ?? "") { e["cost"] = cost }
        if !live {
            if title != (item.title ?? "") { e["title"] = title }
            if price != (item.price.map { String(format: "%.2f", $0) } ?? "") { e["price"] = price }
        }
        return e
    }

    func fill(_ r: ItemFullReply) {
        full = r
        let i = r.item
        notes = i.notes ?? ""; costNote = i.costNote ?? ""; title = i.title ?? ""
        cost = i.cost.map { String(format: "%.2f", $0) } ?? ""
        price = i.price.map { String(format: "%.2f", $0) } ?? ""
        tote = ""; suggest = ""; applied = ""; relistedAs = ""
    }

    func load() async {
        problem = await session.run { fill(try await API.shared.get("/items/" + API.part(sku), as: ItemFullReply.self)) }
    }

    func act(_ action: String, _ body: [String: Any]) {
        Task {
            problem = await session.run {
                struct R: Codable { let done: String }
                done = try await API.shared.send("POST", "/items/\(API.part(sku))/\(action)", body, as: R.self).done
            }
            await load()
        }
    }

    func post(_ action: String, _ body: [String: Any], _ message: String) {
        Task {
            problem = await session.run {
                try await API.shared.sendNoReply("POST", "/items/\(API.part(sku))/\(action)", body)
                done = message
            }
            await load()
        }
    }

    func save() async {
        problem = await session.run {
            try await API.shared.sendNoReply("PATCH", "/items/" + API.part(sku), edits)
            done = "Saved."
        }
        await load()
    }
}
