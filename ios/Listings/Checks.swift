import SwiftUI

// The website's Checks page: records that look wrong, the listing check against eBay, and relists.

struct CheckItem: Codable, Hashable { let sku: String; let title: String?; let detail: JSONValue? }
struct Check: Codable, Hashable { let what: String; let why: String; let items: [CheckItem] }
struct ChecksReply: Codable { let checks: [Check]; let lastListingCheck: String? }

struct ChecksView: View {
    @EnvironmentObject var session: Session
    @State private var reply: ChecksReply?
    @State private var problem: String?

    var body: some View {
        List {
            ProblemRow(text: problem)
            Section {
                NavigationLink("Check listings on eBay") { ListingCheckView() }
                if let reply {
                    Text("Last checked " + (reply.lastListingCheck.map { String($0.replacingOccurrences(of: "T", with: " ").prefix(16)) } ?? "never"))
                        .font(.caption).foregroundStyle(.secondary)
                }
                NavigationLink("Relisted items to link") { RelistsView() }
            }
            if let reply {
                ForEach(reply.checks.filter { !$0.items.isEmpty }, id: \.what) { c in
                    Section {
                        ForEach(c.items, id: \.sku) { i in
                            NavigationLink { ItemDetail(sku: i.sku) } label: {
                                VStack(alignment: .leading) {
                                    HStack { Text(i.sku).font(.caption.monospaced()); Spacer(); Text(i.detail?.text ?? "").font(.caption) }
                                    Text(i.title ?? "(no title)").lineLimit(1)
                                }
                            }
                        }
                    } header: { Text("\(c.what) (\(c.items.count))") } footer: { Text(c.why) }
                }
                if reply.checks.allSatisfy({ $0.items.isEmpty }) { Text("Nothing looks wrong.").foregroundStyle(.secondary) }
            }
        }
        .navigationTitle("Checks")
        .refreshable { await load() }
        .task { await load() }
    }

    func load() async { problem = await session.run { reply = try await API.shared.get("/checks") } }
}

struct LiveRow: Codable, Hashable { let sku: String?; let title: String?; let quantity: Int?; let tote: String?; let listingId: String?; let ebayQuantity: Int? }
struct ListingCheckReply: Codable { let live: Int; let listed: Int; let notLive: [LiveRow]; let unknown: [LiveRow]; let quantity: [LiveRow] }

/// Ask eBay which listings are live (read only) and fix what differs, ticking what to change.
struct ListingCheckView: View {
    @EnvironmentObject var session: Session
    @State private var reply: ListingCheckReply?
    @State private var problem: String?
    @State private var done: String?
    @State private var busy = false
    @State private var endTicked: Set<String> = []
    @State private var qtyTicked: Set<String> = []

    var body: some View {
        List {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green) }
            if busy { ProgressView("Asking eBay…") }
            if let r = reply {
                Text("\(r.live) live on eBay, \(r.listed) listed here. Nothing has changed yet.").font(.callout)
                if !r.notLive.isEmpty {
                    Section {
                        tickRows(r.notLive, $endTicked) { "\($0.quantity ?? 0) left here" }
                        Button("Mark \(endTicked.count) Ended") { Task { await end() } }.disabled(endTicked.isEmpty)
                    } header: { Text("Listed here, not live on eBay (\(r.notLive.count))") } footer: {
                        Text("Usually ended on eBay, or sold and not synced yet: get new orders first.")
                    }
                }
                if !r.quantity.isEmpty {
                    Section {
                        tickRows(r.quantity, $qtyTicked) { "here \($0.quantity ?? 0), eBay \($0.ebayQuantity ?? 0)" }
                        Button("Use eBay's numbers for \(qtyTicked.count)") { Task { await quantities() } }.disabled(qtyTicked.isEmpty)
                    } header: { Text("Quantity left differs (\(r.quantity.count))") }
                }
                if !r.unknown.isEmpty {
                    Section("Live on eBay, not in our records (\(r.unknown.count))") {
                        ForEach(r.unknown, id: \.self) { u in
                            VStack(alignment: .leading) {
                                Text(u.title ?? "").lineLimit(2)
                                Text("Listing \(u.listingId ?? "")" + (u.sku.map { ", SKU \($0)" } ?? "")).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }
        }
        .navigationTitle("Listing check")
        .task { if reply == nil { await check() } }
        .refreshable { await check() }
    }

    func tickRows(_ rows: [LiveRow], _ ticked: Binding<Set<String>>, detail: @escaping (LiveRow) -> String) -> some View {
        ForEach(rows.filter { $0.sku != nil }, id: \.self) { r in
            let sku = r.sku!
            Button {
                if ticked.wrappedValue.contains(sku) { ticked.wrappedValue.remove(sku) } else { ticked.wrappedValue.insert(sku) }
            } label: {
                HStack {
                    Image(systemName: ticked.wrappedValue.contains(sku) ? "checkmark.circle.fill" : "circle").font(.title3)
                    VStack(alignment: .leading) {
                        HStack { Text(sku).font(.caption.monospaced()); Text(r.tote ?? "").font(.caption.bold()); Spacer(); Text(detail(r)).font(.caption) }
                        Text(r.title ?? "").lineLimit(1)
                    }
                }
            }.foregroundStyle(.primary)
        }
    }

    func check() async {
        busy = true
        defer { busy = false }
        problem = await session.run { reply = try await API.shared.send("POST", "/sync/listings") }
    }

    func end() async {
        problem = await session.run {
            struct R: Codable { let done: String }
            done = try await API.shared.send("POST", "/items/bulk", ["skus": Array(endTicked), "action": "status", "status": "ENDED",
                                                                    "note": "not live on eBay (listing check)"], as: R.self).done
            endTicked = []
        }
        await check()
    }

    func quantities() async {
        guard let r = reply else { return }
        var q: [String: Int] = [:]
        for row in r.quantity { if let s = row.sku, qtyTicked.contains(s), let n = row.ebayQuantity { q[s] = n } }
        problem = await session.run {
            struct R: Codable { let changed: Int }
            let c: R = try await API.shared.send("POST", "/listings/quantities", ["quantities": q])
            done = "Updated units left on \(c.changed) item\(c.changed == 1 ? "" : "s")."
            qtyTicked = []
        }
        await check()
    }
}

struct RelistPair: Codable, Hashable { let old: String; let new: String; let oldTitle: String?; let newTitle: String? }
struct RelistsReply: Codable { let pairs: [RelistPair]; let unlinked: [Item] }

/// Cancelled, returned or ended items that were listed again: link each to its new SKU.
struct RelistsView: View {
    @EnvironmentObject var session: Session
    @State private var reply: RelistsReply?
    @State private var problem: String?
    @State private var done: String?

    var body: some View {
        List {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green) }
            if let r = reply {
                if !r.pairs.isEmpty {
                    Section {
                        ForEach(r.pairs, id: \.self) { p in
                            VStack(alignment: .leading, spacing: 4) {
                                Text("\(p.old) → \(p.new)").font(.caption.monospaced())
                                Text(p.oldTitle ?? "").lineLimit(1).font(.callout)
                                Button("Link") { Task { await link(p.old, p.new) } }.buttonStyle(.bordered)
                            }
                        }
                    } header: { Text("Matched by title") } footer: { Text("Linking says the old item was listed again as the new one.") }
                }
                Section("Not matched (\(r.unlinked.count))") {
                    ForEach(r.unlinked) { i in NavigationLink { ItemDetail(sku: i.sku) } label: { ItemRow(item: i) } }
                }
            }
        }
        .navigationTitle("Relists")
        .refreshable { await load() }
        .task { await load() }
    }

    func load() async { problem = await session.run { reply = try await API.shared.get("/relists") } }

    func link(_ old: String, _ new: String) async {
        problem = await session.run {
            try await API.shared.sendNoReply("POST", "/items/\(API.part(old))/relisted-as", ["sku": new])
            done = "Linked \(old) to \(new)."
        }
        await load()
    }
}
