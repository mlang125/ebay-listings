import SwiftUI

struct ShipView: View {
    var body: some View { NavigationStack { PickListView() } }
}

/// Sold items waiting to ship, by tote. Tap one to move it to the next step.
struct PickListView: View {
    @EnvironmentObject var session: Session
    @State private var items: [PickItem] = []
    @State private var problem: String?
    @State private var chosen: PickItem?
    @State private var selecting = false
    @State private var selected: Set<String> = []
    @State private var done: String?

    let steps = [("LABEL_PRINTED", "Label printed"), ("PACKAGED", "Packed"), ("SENT_TO_POST_OFFICE", "Dropped off")]

    var body: some View {
        List {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green) }
            if items.isEmpty && problem == nil { Text("Nothing waiting to ship.").foregroundStyle(.secondary) }
            ForEach(Dictionary(grouping: items, by: { $0.tote ?? "?" }).sorted(by: { $0.key < $1.key }), id: \.key) { tote, rows in
                Section(tote) {
                    ForEach(rows) { r in
                        Button { if selecting { toggle(r.sku) } else { chosen = r } } label: {
                            HStack {
                            if selecting { Image(systemName: selected.contains(r.sku) ? "checkmark.circle.fill" : "circle").font(.title2) }
                            VStack(alignment: .leading) {
                                HStack {
                                    Text(r.sku).font(.caption.monospaced())
                                    Text(label(r.status)).font(.caption).foregroundStyle(.secondary)
                                    if r.missingSince != nil { Text("missing").font(.caption).foregroundStyle(.red) }
                                    Spacer()
                                    if let by = r.shipBy { Text("by \(by)").font(.caption) }
                                }
                                if r.tracking != nil {
                                    Text("Label: " + (r.carrierStatus ?? "not scanned yet")).font(.caption).foregroundStyle(.secondary)
                                }
                                Text(r.title ?? "").lineLimit(2)
                            }
                            }
                        }.foregroundStyle(.primary)
                    }
                }
            }
        }
        .navigationTitle("Pick list")
        .toolbar { Button(selecting ? "Done" : "Select") { selecting.toggle(); selected = [] }.disabled(items.isEmpty) }
        .safeAreaInset(edge: .bottom) {
            if selecting && !selected.isEmpty {
                HStack {
                    Text("\(selected.count) ticked").bold()
                    Spacer()
                    Menu("Mark them") {
                        ForEach(steps, id: \.0) { step, name in Button(name) { Task { await packAll(step) } } }
                    }.bold()
                }.padding().background(.bar)
            }
        }
        .confirmationDialog(chosen?.title ?? "", isPresented: Binding(get: { chosen != nil }, set: { if !$0 { chosen = nil } }), titleVisibility: .visible) {
            ForEach(steps, id: \.0) { step, name in
                Button(name) { if let c = chosen { Task { await pack(c.sku, step) } } }
            }
        }
        .refreshable { await load() }
        .task { await load() }
    }

    func load() async { problem = await session.run { items = try await API.shared.get("/picklist", as: PickListReply.self).items } }

    func toggle(_ sku: String) { if selected.contains(sku) { selected.remove(sku) } else { selected.insert(sku) } }

    func packAll(_ step: String) async {
        problem = await session.run {
            let r: PackReply = try await API.shared.send("POST", "/pack", ["skus": Array(selected), "step": step])
            done = "\(r.changed.count) marked." + (r.skipped.isEmpty ? "" : " \(r.skipped.count) skipped (already there, or not waiting to ship).")
        }
        selected = []; selecting = false
        await load()
    }

    func pack(_ sku: String, _ step: String) async {
        problem = await session.run { _ = try await API.shared.send("POST", "/pack", ["sku": sku, "step": step], as: PackReply.self) }
        await load()
    }
}
