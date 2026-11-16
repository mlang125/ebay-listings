import Charts
import SwiftUI

// The website's Sales, Activity and People pages.

struct Period: Codable, Hashable { let items: Int; let sales: Double }
struct SalesSummary: Codable, Hashable {
    let items: Int; let orders: Int; let sales: Double; let average: Double?; let median: Double?; let shipping: Double?
    let cancelled: Int?; let cancelRate: Double?; let last7: Period?; let last30: Period?; let sellThrough30: Double?; let since: String?
}
struct SalesMonth: Codable, Hashable { let month: String; let items: Int; let orders: Int; let sales: Double; let average: Double?; let cancelled: Int? }
struct PriceBand: Codable, Hashable { let band: String; let items: Int; let sales: Double; let share: Double? }
struct AgeBand: Codable, Hashable { let band: String; let items: Int }
struct ActiveListings: Codable, Hashable { let items: Int; let asking: Double?; let averageAsking: Double?; let medianAge: Int?; let ages: [AgeBand] }
struct SalesReply: Codable { let summary: SalesSummary; let months: [SalesMonth]; let bands: [PriceBand]; let active: ActiveListings }

func percent(_ v: Double?) -> String { v.map { ($0 * 100).formatted(.number.precision(.fractionLength(0...1))) + "%" } ?? "" }

struct SalesView: View {
    @EnvironmentObject var session: Session
    @State private var r: SalesReply?
    @State private var problem: String?

    var body: some View {
        List {
            ProblemRow(text: problem)
            if let r {
                Section("Item sales" + (r.summary.since.map { " since \($0)" } ?? "")) {
                    LabeledContent("Items sold", value: "\(r.summary.items)")
                    LabeledContent("Sales", value: money(r.summary.sales))
                    LabeledContent("Average / median", value: "\(money(r.summary.average)) / \(money(r.summary.median))")
                    if let l = r.summary.last7 { LabeledContent("Last 7 days", value: "\(l.items) items, \(money(l.sales))") }
                    if let l = r.summary.last30 { LabeledContent("Last 30 days", value: "\(l.items) items, \(money(l.sales))") }
                    if let s = r.summary.sellThrough30 { LabeledContent("Sell-through (30 days)", value: percent(s)) }
                    if let c = r.summary.cancelRate { LabeledContent("Cancelled", value: "\(r.summary.cancelled ?? 0) (\(percent(c)))") }
                    if let s = r.summary.shipping { LabeledContent("Shipping paid by buyers", value: money(s)) }
                }
                Section("By month") {
                    Chart(r.months.reversed(), id: \.month) { m in
                        BarMark(x: .value("Month", String(m.month.suffix(5))), y: .value("Sales", m.sales))
                    }
                    .chartYAxis { AxisMarks { v in AxisGridLine(); AxisValueLabel { if let d = v.as(Double.self) { Text(d.formatted(.currency(code: "USD").precision(.fractionLength(0)))) } } } }
                    .frame(height: 180)
                    ForEach(r.months, id: \.month) { m in LabeledContent(m.month, value: "\(m.items) items, \(money(m.sales))") }
                }
                Section("By sale price") {
                    ForEach(r.bands, id: \.band) { b in LabeledContent(b.band, value: "\(b.items) items, \(money(b.sales))") }
                }
                Section("Listed now") {
                    LabeledContent("Listings", value: "\(r.active.items)")
                    if let a = r.active.asking { LabeledContent("Asking in total", value: money(a)) }
                    if let a = r.active.averageAsking { LabeledContent("Average asking", value: money(a)) }
                    if let d = r.active.medianAge { LabeledContent("Median days listed", value: "\(d)") }
                    ForEach(r.active.ages, id: \.band) { a in LabeledContent(a.band, value: "\(a.items)") }
                }
            }
        }
        .navigationTitle("Sales")
        .refreshable { await load() }
        .task { await load() }
    }

    func load() async { problem = await session.run { r = try await API.shared.get("/sales") } }
}

struct ActivityEvent: Codable, Hashable, Identifiable {
    let id: Int; let at: String; let action: String; let actor: String?; let entity: String; let entityId: String
    let fromStatus: String?; let toStatus: String?; let user: String?; let data: JSONValue?
}
struct ActivityReply: Codable { let events: [ActivityEvent]; let people: [[JSONValue]] }

/// Who did what, newest first; filter by person or by a SKU or tote.
struct ActivityView: View {
    @EnvironmentObject var session: Session
    @State private var events: [ActivityEvent] = []
    @State private var people: [String] = []
    @State private var who = ""
    @State private var q = ""
    @State private var more = true
    @State private var problem: String?

    var body: some View {
        List {
            ProblemRow(text: problem)
            Picker("Who", selection: $who) {
                Text("Everyone").tag("")
                ForEach(people, id: \.self) { Text($0).tag($0) }
            }
            ForEach(events) { e in
                VStack(alignment: .leading, spacing: 2) {
                    HStack {
                        Text(e.user ?? "(\(e.actor ?? ""))").bold()
                        Text(e.action.replacingOccurrences(of: "_", with: " "))
                        Spacer()
                        Text(e.at.replacingOccurrences(of: "T", with: " ").prefix(16)).foregroundStyle(.secondary)
                    }.font(.caption)
                    HStack {
                        if e.entity == "item" {
                            NavigationLink(e.entityId) { ItemDetail(sku: e.entityId) }.font(.callout.monospaced())
                        } else if e.entity == "location" {
                            NavigationLink(e.entityId) { ToteDetail(code: e.entityId) }.font(.callout.bold())
                        } else { Text(e.entityId).font(.callout) }
                        if let to = e.toStatus { Text("\(e.fromStatus.map(label) ?? "") → \(label(to))").font(.caption) }
                    }
                    if let d = e.data, d != .null { Text(d.text).font(.caption2).foregroundStyle(.secondary).lineLimit(3) }
                }
            }
            if more && !events.isEmpty { Button("Show more") { Task { await load(append: true) } } }
        }
        .navigationTitle("Activity")
        .searchable(text: $q, prompt: "A SKU or tote")
        .onSubmit(of: .search) { Task { await load() } }
        .onChange(of: q) { if q.isEmpty { Task { await load() } } }
        .task(id: who) { await load() }
        .refreshable { await load() }
    }

    func load(append: Bool = false) async {
        var parts = URLComponents()
        parts.queryItems = [URLQueryItem(name: "limit", value: "100"), URLQueryItem(name: "offset", value: append ? "\(events.count)" : "0")]
            + (who.isEmpty ? [] : [URLQueryItem(name: "who", value: who)]) + (q.isEmpty ? [] : [URLQueryItem(name: "q", value: q)])
        problem = await session.run {
            let r: ActivityReply = try await API.shared.get("/activity?" + (parts.percentEncodedQuery ?? ""))
            events = append ? events + r.events : r.events
            more = r.events.count == 100
            people = r.people.compactMap { if case .string(let s)? = $0.first, !s.hasPrefix("(") { return s } else { return nil } }
        }
    }
}

struct Person: Codable, Hashable, Identifiable { let id: Int; let name: String; let role: String; let active: Bool; let lastIn: String?; let changes: Int? }
struct PeopleReply: Codable { let users: [Person]; let roles: [String] }

/// Everyone who can sign in. Admins add people, reset passwords, change roles and turn accounts off.
struct PeopleView: View {
    @EnvironmentObject var session: Session
    @State private var r: PeopleReply?
    @State private var problem: String?
    @State private var done: String?
    @State private var adding = false
    @State private var name = ""
    @State private var role = "lister"
    @State private var password = ""
    @State private var resetFor: Person?
    @State private var newPassword = ""

    var admin: Bool { session.user?.role == "admin" }

    var body: some View {
        List {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green) }
            if let r {
                ForEach(r.users) { p in
                    HStack {
                        VStack(alignment: .leading) {
                            HStack { Text(p.name).bold(); Text(p.role).foregroundStyle(.secondary); if !p.active { Text("off").foregroundStyle(.red) } }
                            Text("Last in " + (p.lastIn.map { String($0.replacingOccurrences(of: "T", with: " ").prefix(16)) } ?? "never")
                                 + ", \(p.changes ?? 0) changes").font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        if admin {
                            Menu {
                                Button("New password…") { resetFor = p; newPassword = "" }
                                Menu("Role") { ForEach(r.roles, id: \.self) { role in Button(role) { change(["action": "role", "name": p.name, "role": role]) } } }
                                if p.name != session.user?.name {
                                    Button(p.active ? "Turn off" : "Turn on", role: p.active ? .destructive : nil) {
                                        change(["action": p.active ? "disable" : "enable", "name": p.name])
                                    }
                                }
                            } label: { Image(systemName: "ellipsis.circle") }
                        }
                    }
                }
                if admin {
                    Section("Add someone") {
                        TextField("Name", text: $name).textInputAutocapitalization(.never).autocorrectionDisabled()
                        Picker("Role", selection: $role) { ForEach(r.roles, id: \.self) { Text($0).tag($0) } }
                        SecureField("Password", text: $password)
                        Button("Add") { change(["action": "add", "name": name, "role": role, "password": password]); name = ""; password = "" }
                            .disabled(name.isEmpty || password.isEmpty)
                    }
                }
            }
        }
        .navigationTitle("People")
        .alert("New password for \(resetFor?.name ?? "")", isPresented: Binding(get: { resetFor != nil }, set: { if !$0 { resetFor = nil } })) {
            SecureField("Password", text: $newPassword)
            Button("Set") { if let p = resetFor { change(["action": "password", "name": p.name, "password": newPassword]) } }
            Button("Cancel", role: .cancel) {}
        } message: { Text("Their other sign-ins end.") }
        .refreshable { await load() }
        .task { await load() }
    }

    func load() async { problem = await session.run { r = try await API.shared.get("/users") } }

    func change(_ body: [String: Any]) {
        Task {
            problem = await session.run { done = try await API.shared.send("POST", "/users", body, as: DoneReply.self).done }
            await load()
        }
    }
}
