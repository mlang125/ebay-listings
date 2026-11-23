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
    @State private var searching: SimilarSearch?
    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            VStack(spacing: 2) {
                ItemThumb(sku: item.sku)
                SimilarButton(by: "image") { searching = SimilarSearch(by: "image") }
            }
            VStack(alignment: .leading, spacing: 2) {
                HStack {
                    Text(item.sku).font(.caption.monospaced())
                    Text(label(item.status)).font(.caption).foregroundStyle(.secondary)
                    if item.missingSince != nil { Text("missing").font(.caption).foregroundStyle(.red) }
                    Spacer()
                    Text(item.tote ?? "?").font(.caption.bold())
                }
                HStack(alignment: .top) {
                    Text(item.title ?? "(no title)").lineLimit(2)
                    Spacer(minLength: 0)
                    SimilarButton(by: "title") { searching = SimilarSearch(by: "title") }
                }
                if let p = item.price { Text(money(p)).font(.caption).foregroundStyle(.secondary) }
            }
        }
        .sheet(item: $searching) { s in SimilarSheet(sku: item.sku, by: s.by) }
    }
}

/// Which eBay search sheet is open: "image" (by photo) or "title".
struct SimilarSearch: Identifiable { let by: String; var id: String { by } }

/// An item's main picture, small (its draft photo, or the listing's picture on eBay). Grey when there's none.
struct ItemThumb: View {
    let sku: String
    var size: CGFloat = 44
    var body: some View {
        AuthImage(path: "/items/\(sku)/thumb")
            .frame(width: size, height: size)
            .clipShape(RoundedRectangle(cornerRadius: 6))
    }
}

/// A small icon that opens the "like this on eBay" sheet: a camera for by photo, a magnifier for by title.
struct SimilarButton: View {
    let by: String
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            Image(systemName: by == "image" ? "camera.viewfinder" : "magnifyingglass")
                .font(.footnote).frame(width: 32, height: 28)
        }
        .buttonStyle(.borderless)
        .accessibilityLabel(by == "image" ? "Search eBay by photo" : "Search eBay by title")
    }
}

/// Listings like this item for sale on eBay now, item price plus shipping. Tapping one opens it in the browser;
/// "Sold on eBay" opens eBay's sold listings for the same words.
struct SimilarSheet: View {
    @EnvironmentObject var session: Session
    @Environment(\.dismiss) private var dismiss
    let sku: String
    let by: String
    @State private var reply: SimilarReply?
    @State private var problem: String?

    var body: some View {
        NavigationStack {
            List {
                ProblemRow(text: problem ?? reply?.error)
                if let reply {
                    Section {
                        if let q = reply.query { Text((reply.by == "image" ? "Closest match: " : "Searched: ") + "\u{201C}\(q)\u{201D}").font(.caption).foregroundStyle(.secondary) }
                        if let m = reply.summary.median, let lo = reply.summary.low, let hi = reply.summary.high {
                            Text("For sale now: \(reply.summary.count) · middle \(money(m)) · \(money(lo)) to \(money(hi))").font(.subheadline)
                        } else if reply.error == nil {
                            Text("Nothing like it for sale on eBay right now.").foregroundStyle(.secondary)
                        }
                        Text("Price + shipping; asking prices, not sales.").font(.caption).foregroundStyle(.secondary)
                    }
                    Section {
                        ForEach(Array(reply.rows.enumerated()), id: \.offset) { _, r in SimilarRow(row: r) }
                    }
                } else if problem == nil {
                    HStack { ProgressView(); Text("Searching eBay…").foregroundStyle(.secondary) }
                }
            }
            .navigationTitle("Like \(sku) · by \(by == "image" ? "photo" : "title")")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } }
                if let w = reply?.webUrl, let url = URL(string: w) {
                    ToolbarItem(placement: .primaryAction) { Link("Sold on eBay", destination: url) }
                }
            }
        }
        .task {
            problem = await session.run {
                reply = try await API.shared.get("/items/\(sku)/similar?by=\(by)")
            }
        }
    }
}

struct SimilarRow: View {
    let row: SimilarListing
    var body: some View {
        let content = HStack(spacing: 10) {
            AsyncImage(url: row.image.flatMap(URL.init(string:))) { img in img.resizable().scaledToFill() } placeholder: { Color.gray.opacity(0.2) }
                .frame(width: 44, height: 44).clipShape(RoundedRectangle(cornerRadius: 6))
            VStack(alignment: .leading, spacing: 2) {
                Text(row.title).font(.subheadline).lineLimit(3)
                if let c = row.condition { Text(c).font(.caption).foregroundStyle(.secondary) }
            }
            Spacer(minLength: 4)
            VStack(alignment: .trailing, spacing: 2) {
                if let t = row.total { Text(money(t)).font(.subheadline.bold()) }
                if let p = row.price {
                    Text(money(p) + " + " + (row.shipping.map { $0 == 0 ? "free" : money($0) } ?? "ship ?"))
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
        }
        if let u = row.url, let url = URL(string: u) {
            Link(destination: url) { content }.foregroundStyle(.primary)
        } else {
            content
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
    @State private var searching: SimilarSearch?

    var item: Item? { full?.item }
    var live: Bool { item?.status == "LISTED" }

    var body: some View {
        Form {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green) }
            if let item, let full {
                Section {
                    HStack(alignment: .top, spacing: 12) {
                        ItemThumb(sku: item.sku, size: 88)
                        Text(item.title ?? "(no title)").font(.headline)
                    }
                    HStack {
                        Button { searching = SimilarSearch(by: "image") } label: { Label("By photo", systemImage: "camera.viewfinder").lineLimit(1).fixedSize() }.buttonStyle(.bordered)
                        Button { searching = SimilarSearch(by: "title") } label: { Label("By title", systemImage: "magnifyingglass").lineLimit(1).fixedSize() }.buttonStyle(.bordered)
                    }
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
        .task {
            await load()
            #if DEBUG
            // Simulator checks: -debugSimilar image|title opens the eBay sheet on the first item opened.
            if let by = UserDefaults.standard.string(forKey: "debugSimilar") {
                UserDefaults.standard.removeObject(forKey: "debugSimilar")
                searching = SimilarSearch(by: by)
            }
            #endif
        }
        .sheet(isPresented: $printing) { PrintSheet(kind: .stickers, codes: [item?.sku ?? sku]) }
        .sheet(item: $searching) { s in SimilarSheet(sku: sku, by: s.by) }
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
